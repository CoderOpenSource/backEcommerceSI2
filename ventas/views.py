# ventas/views.py
from decimal import Decimal
from datetime import datetime, timedelta

from django.db import models, transaction
from django.utils import timezone
from django.utils.timezone import make_aware

from dateutil.relativedelta import relativedelta

from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.response import Response

from ventas.pagination import CustomPagination
from usuarios.utils.bitacora_utils import registrar_bitacora
from ventas.utils.notificaciones import enviar_notificacion_campaña_activa

from .models import (
    TipoPago, Carrito, ItemCarrito, Venta, Factura,
    CampañaDescuento, Descuento, Cupon, Segmento, UserCupon  # 👈 incluye UserCupon
)
from .serializers import (
    TipoPagoSerializer, CarritoSerializer, ItemCarritoSerializer,
    VentaSerializer, CarritoConItemsSerializer, FacturaSerializer,
    CampañaDescuentoSerializer, DescuentoSerializer, CuponSerializer,
    SegmentoSerializer,
    UserCuponSerializer, CanjearCuponSerializer   # 👈 nuevos
)

# Services de cupones
from .services import (
    validar_cupon_para_usuario,
    calcular_descuento_sobre_subtotal,
    CuponError,
)


# ========================= Tipos de Pago =========================
class TipoPagoViewSet(viewsets.ModelViewSet):
    queryset = TipoPago.objects.all()
    serializer_class = TipoPagoSerializer
    permission_classes = [permissions.IsAuthenticated]

    def perform_create(self, serializer):
        tipo = serializer.save()
        registrar_bitacora(self.request, 'Creó un tipo de pago', modulo='Pagos', objeto_afectado=tipo.nombre)

    def perform_update(self, serializer):
        tipo = serializer.save()
        registrar_bitacora(self.request, 'Actualizó un tipo de pago', modulo='Pagos', objeto_afectado=tipo.nombre)

    def perform_destroy(self, instance):
        registrar_bitacora(self.request, 'Eliminó un tipo de pago', modulo='Pagos', objeto_afectado=instance.nombre)
        instance.delete()


# ========================= Carrito =========================
class CarritoViewSet(viewsets.ModelViewSet):
    serializer_class = CarritoSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return (Carrito.objects
                .filter(usuario=self.request.user)
                .select_related('usuario', 'cupon')
                .prefetch_related('items__producto'))

    def perform_create(self, serializer):
        carrito = serializer.save()
        registrar_bitacora(self.request, 'Creó un carrito', modulo='Carrito', referencia_id=str(carrito.id))

    def perform_update(self, serializer):
        carrito = serializer.save()
        registrar_bitacora(self.request, 'Actualizó un carrito', modulo='Carrito', referencia_id=str(carrito.id))

    def perform_destroy(self, instance):
        registrar_bitacora(self.request, 'Eliminó un carrito', modulo='Carrito', referencia_id=str(instance.id))
        instance.delete()

    @action(detail=False, methods=['get'], url_path='activo')
    def obtener_carrito_activo(self, request):
        carrito = (Carrito.objects
                   .select_related('usuario', 'cupon')
                   .prefetch_related('items__producto')
                   .filter(usuario=request.user, estado='activo')
                   .first())
        if carrito:
            serializer = self.get_serializer(carrito)
            return Response(serializer.data)
        return Response({'detalle': 'No hay carrito activo'}, status=status.HTTP_404_NOT_FOUND)

    @action(detail=False, methods=['get'], url_path='total-items')
    def contar_items_carrito(self, request):
        user = request.user
        carrito = (Carrito.objects
                   .filter(usuario=user, estado='activo')
                   .prefetch_related('items')
                   .first())
        if not carrito:
            return Response({'total_items': 0, 'total_cantidad': 0})

        total_items = carrito.items.count()
        total_cantidad = sum(item.cantidad for item in carrito.items.all())

        return Response({
            'total_items': total_items,
            'total_cantidad': total_cantidad
        })

    @action(detail=False, methods=['get'], url_path='todos', permission_classes=[permissions.IsAuthenticated])
    def obtener_todos_los_carritos(self, request):
        carritos = (Carrito.objects
                    .prefetch_related('items__producto')
                    .select_related('usuario', 'cupon')
                    .all()
                    .order_by('-fecha_actualizacion'))
        serializer = CarritoConItemsSerializer(carritos, many=True)
        return Response(serializer.data)

    # =============== CUPONES: aplicar y remover en el mismo ViewSet ===============
    @action(detail=False, methods=['post'], url_path='aplicar-cupon')
    @transaction.atomic
    def aplicar_cupon(self, request):
        codigo = (request.data.get('codigo') or '').strip().upper()
        user = request.user

        # 🔒 Lock del carrito
        carrito = (Carrito.objects
                   .select_for_update()
                   .filter(usuario=user, estado='activo')
                   .first())
        if not carrito:
            return Response({'detalle': 'No hay carrito activo.'}, status=status.HTTP_400_BAD_REQUEST)

        if not carrito.items.exists():
            return Response({'detalle': 'El carrito está vacío.'}, status=status.HTTP_400_BAD_REQUEST)

        subtotal = Decimal(str(carrito.total_estimado or '0'))

        # Buscar cupón
        try:
            cupon = Cupon.objects.get(codigo=codigo)
        except Cupon.DoesNotExist:
            return Response({'detalle': 'Cupón inválido.'}, status=status.HTTP_400_BAD_REQUEST)

        # Validaciones de negocio (vigencia / segmentos / allowlist / límites)
        try:
            validar_cupon_para_usuario(cupon, user)
        except CuponError as e:
            return Response({'detalle': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        # Si requiere canje: debe existir un UserCupon disponible para ESTE usuario
        if cupon.requiere_canje:
            uc = (UserCupon.objects
                  .select_for_update()
                  .filter(usuario=user, cupon=cupon, estado='disponible')
                  .first())
            if not uc:
                return Response(
                    {'detalle': 'Debes canjear este cupón antes de aplicarlo.'},
                    status=status.HTTP_400_BAD_REQUEST
                )

        # Mínimo de compra con el subtotal real del carrito
        if cupon.minimo_compra and subtotal < cupon.minimo_compra:
            return Response(
                {'detalle': f'Mínimo de compra: {cupon.minimo_compra}'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Calcular descuento y guardar en carrito
        descuento = calcular_descuento_sobre_subtotal(cupon, subtotal)

        carrito.cupon = cupon
        carrito.descuento_aplicado = descuento
        carrito.save(update_fields=['cupon', 'descuento_aplicado', 'fecha_actualizacion'])

        total = subtotal - descuento
        if total < 0:
            total = Decimal('0.00')

        return Response({
            'codigo': cupon.codigo,
            'tipo': cupon.tipo,
            'valor': str(cupon.valor or 0),
            'subtotal': str(subtotal),
            'descuento': str(descuento),
            'total': str(total),
            'requiere_canje': cupon.requiere_canje,
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['delete'], url_path='remover-cupon')
    @transaction.atomic
    def remover_cupon(self, request):
        user = request.user
        carrito = (Carrito.objects
                   .select_for_update()
                   .filter(usuario=user, estado='activo')
                   .first())
        if not carrito:
            return Response({'detalle': 'No hay carrito activo.'}, status=status.HTTP_400_BAD_REQUEST)

        carrito.cupon = None
        carrito.descuento_aplicado = Decimal('0.00')
        carrito.save(update_fields=['cupon', 'descuento_aplicado', 'fecha_actualizacion'])

        subtotal = Decimal(str(carrito.total_estimado))

        registrar_bitacora(request, 'Removió cupón del carrito', modulo='Carrito', referencia_id=str(carrito.id))

        return Response({
            'detalle': 'Cupón removido',
            'subtotal': str(subtotal),
            'total': str(subtotal),
        }, status=status.HTTP_200_OK)


# ========================= Ítems de Carrito =========================
class ItemCarritoViewSet(viewsets.ModelViewSet):
    serializer_class = ItemCarritoSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        return (ItemCarrito.objects
                .filter(carrito__usuario=user, carrito__estado='activo')
                .select_related('carrito', 'producto'))

    def perform_create(self, serializer):
        item = serializer.save()
        registrar_bitacora(
            self.request,
            'Agregó un producto al carrito',
            modulo='Carrito',
            referencia_id=str(item.carrito.id)
        )

    def perform_update(self, serializer):
        item = serializer.save()
        registrar_bitacora(
            self.request,
            'Actualizó un ítem del carrito',
            modulo='Carrito',
            referencia_id=str(item.carrito.id)
        )

    def perform_destroy(self, instance):
        carrito = instance.carrito
        precio_unitario = instance.producto.get_precio_con_descuento()
        cantidad = instance.cantidad

        carrito.total_estimado -= Decimal(str(precio_unitario)) * cantidad
        instance.delete()

        if not carrito.items.exists():
            carrito.total_estimado = Decimal('0.00')

        carrito.save()

        registrar_bitacora(
            self.request,
            'Eliminó un ítem del carrito',
            modulo='Carrito',
            referencia_id=str(carrito.id)
        )


# ========================= Ventas =========================
class VentaViewSet(viewsets.ModelViewSet):
    serializer_class = VentaSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = CustomPagination

    def get_queryset(self):
        user = self.request.user
        queryset = (Venta.objects
                    .filter(usuario=user)
                    .select_related('usuario', 'tipo_pago')
                    .prefetch_related('detalles__producto')
                    .order_by('-fecha_venta'))

        filtro = self.request.query_params.get('filtro')
        desde = self.request.query_params.get('desde')
        hasta = self.request.query_params.get('hasta')

        hoy = datetime.now()
        if filtro == 'hoy':
            inicio = make_aware(hoy.replace(hour=0, minute=0, second=0))
            fin = make_aware(hoy.replace(hour=23, minute=59, second=59))
            queryset = queryset.filter(fecha_venta__range=(inicio, fin))

        elif filtro == 'ayer':
            ayer = hoy - timedelta(days=1)
            inicio = make_aware(ayer.replace(hour=0, minute=0, second=0))
            fin = make_aware(ayer.replace(hour=23, minute=59, second=59))
            queryset = queryset.filter(fecha_venta__range=(inicio, fin))

        elif filtro == 'mes':
            inicio_mes = hoy.replace(day=1)
            fin_mes = (inicio_mes + relativedelta(months=1)) - timedelta(seconds=1)
            queryset = queryset.filter(
                fecha_venta__range=(make_aware(inicio_mes), make_aware(fin_mes))
            )

        elif desde and hasta:
            try:
                desde_date = make_aware(datetime.strptime(desde, "%Y-%m-%d"))
                hasta_date = make_aware(datetime.strptime(hasta, "%Y-%m-%d"))
                queryset = queryset.filter(fecha_venta__range=(desde_date, hasta_date))
            except ValueError:
                pass

        return queryset

    def perform_create(self, serializer):
        venta = serializer.save()
        registrar_bitacora(self.request, 'Confirmó una venta', modulo='Ventas', referencia_id=str(venta.id))

    def perform_update(self, serializer):
        venta = serializer.save()
        registrar_bitacora(self.request, 'Actualizó una venta', modulo='Ventas', referencia_id=str(venta.id))

    def perform_destroy(self, instance):
        registrar_bitacora(self.request, 'Eliminó una venta', modulo='Ventas', referencia_id=str(instance.id))
        instance.delete()

    @action(detail=False, methods=['get'], url_path='todas')
    def todas_las_ventas(self, request):
        ventas = (Venta.objects
                  .select_related('usuario', 'tipo_pago')
                  .prefetch_related('detalles__producto')
                  .order_by('-fecha_venta'))
        serializer = self.get_serializer(ventas, many=True)
        return Response(serializer.data)


# ========================= Descuentos / Campañas =========================
class CampañaDescuentoViewSet(viewsets.ModelViewSet):
    queryset = CampañaDescuento.objects.all().order_by('-fecha_inicio')
    serializer_class = CampañaDescuentoSerializer
    permission_classes = [permissions.IsAuthenticated]

    def perform_create(self, serializer):
        campaña = serializer.save()
        registrar_bitacora(
            self.request,
            accion='Creó una campaña de descuentos',
            modulo='Descuentos',
            objeto_afectado=campaña.nombre
        )
        enviar_notificacion_campaña_activa(campaña)

    def perform_update(self, serializer):
        campaña = serializer.save()
        registrar_bitacora(
            self.request,
            accion='Actualizó una campaña de descuentos',
            modulo='Descuentos',
            objeto_afectado=campaña.nombre
        )

    def perform_destroy(self, instance):
        registrar_bitacora(
            self.request,
            accion='Eliminó una campaña de descuentos',
            modulo='Descuentos',
            objeto_afectado=instance.nombre
        )
        instance.delete()


class DescuentoViewSet(viewsets.ModelViewSet):
    queryset = Descuento.objects.select_related('producto', 'campaña').all()
    serializer_class = DescuentoSerializer
    permission_classes = [permissions.IsAuthenticated]

    def perform_create(self, serializer):
        d = serializer.save()
        registrar_bitacora(self.request, 'Creó un descuento', modulo='Descuentos', objeto_afectado=d.producto.nombre)

    def perform_update(self, serializer):
        d = serializer.save()
        registrar_bitacora(self.request, 'Actualizó un descuento', modulo='Descuentos', objeto_afectado=d.producto.nombre)

    def perform_destroy(self, instance):
        registrar_bitacora(self.request, 'Eliminó un descuento', modulo='Descuentos', objeto_afectado=instance.producto.nombre)
        instance.delete()


# ========================= Facturas =========================
class FacturaViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Factura.objects.select_related('venta', 'venta__usuario').order_by('-fecha_emision')
    serializer_class = FacturaSerializer
    permission_classes = [permissions.IsAuthenticated]

    def list(self, request, *args, **kwargs):
        registrar_bitacora(request, 'Consultó la lista de facturas', modulo='Facturación')
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        factura = self.get_object()
        registrar_bitacora(request, f'Consultó la factura #{factura.numero_factura}', modulo='Facturación')
        return super().retrieve(request, *args, **kwargs)


# ========================= Cupones =========================
class CuponViewSet(viewsets.ModelViewSet):
    queryset = (Cupon.objects
                .all()
                .order_by('-creado')
                .prefetch_related('usuarios_permitidos', 'segmentos'))
    serializer_class = CuponSerializer
    permission_classes = [permissions.IsAuthenticated]

    @action(detail=False, methods=['get'], url_path='mis')
    def mis_cupones(self, request):
        """
        Elegibles HOY (vigentes) por reglas backend (segmentos/allowlist/limites),
        sin considerar subtotal. Útil para mostrar “Te puede aplicar”, con
        flag requiere_canje para que el front pida canje cuando toque.
        """
        user = request.user
        now = timezone.now()

        base_qs = (Cupon.objects
                   .filter(activo=True)
                   .filter(models.Q(fecha_inicio__isnull=True) | models.Q(fecha_inicio__lte=now))
                   .filter(models.Q(fecha_fin__isnull=True) | models.Q(fecha_fin__gte=now))
                   .prefetch_related('usuarios_permitidos', 'segmentos')
                   .order_by('-creado'))

        resultados = []
        for cupon in base_qs:
            try:
                validar_cupon_para_usuario(cupon, user)
            except CuponError:
                continue

            data = CuponSerializer(cupon).data
            data['usos_totales'] = cupon.usos.count()
            data['usos_del_usuario'] = cupon.usos.filter(usuario=user).count()
            resultados.append(data)

        return Response(resultados, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='mios')
    def mis_canjeados(self, request):
        """
        Retorna la 'cartera' del usuario: UserCupon del usuario (por defecto, disponibles).
        Permite ?estado=disponible|usado|expirado|all
        """
        estado = (request.query_params.get('estado') or 'disponible').lower()
        q = UserCupon.objects.filter(usuario=request.user).select_related('cupon')
        if estado in ('disponible', 'usado', 'expirado'):
            q = q.filter(estado=estado)
        serializer = UserCuponSerializer(q.order_by('-creado'), many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    from rest_framework import status
    from rest_framework.decorators import action
    from rest_framework.response import Response
    from django.db import transaction
    import traceback
    @action(detail=False, methods=['post'], url_path='canjear')
    @transaction.atomic
    def canjear(self, request):
        """
        Canjea un código y lo agrega a la cuenta del usuario como UserCupon(disponible).
        Aplica solo para cupones con requiere_canje=True.
        """
        raw = (request.data.get('codigo') or '')
        codigo = raw.strip().upper()
        print(f"[Cupones.canjear] user_id={request.user.id} username={request.user.username} "
              f"raw='{raw}' norm='{codigo}'")

        # Normalizamos el payload por si llega con espacios/minúsculas
        payload = {'codigo': codigo}

        serializer = CanjearCuponSerializer(data=payload, context={'request': request})

        # No levantes excepción directa: imprime errores primero
        if not serializer.is_valid():
            print(f"[Cupones.canjear] VALIDATION_ERRORS={serializer.errors}")
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        try:
            uc = serializer.save()
        except Exception as ex:
            print("[Cupones.canjear] ERROR en serializer.save():", ex)
            traceback.print_exc()
            return Response({'detalle': 'Error al canjear el cupón.'},
                            status=status.HTTP_400_BAD_REQUEST)

        print(f"[Cupones.canjear] OK -> UserCupon id={uc.id} cupon={uc.cupon.codigo} estado={uc.estado}")

        registrar_bitacora(request, 'Canjeó un cupón', modulo='Cupones', objeto_afectado=uc.cupon.codigo)
        return Response(UserCuponSerializer(uc).data, status=status.HTTP_201_CREATED)

# ========================= Segmentos (CRUD) =========================
class SegmentoViewSet(viewsets.ModelViewSet):
    queryset = Segmento.objects.all().order_by('-creado')
    serializer_class = SegmentoSerializer
    permission_classes = [permissions.IsAuthenticated]
