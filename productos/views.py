from rest_framework import viewsets
from .models import Categoria, Subcategoria, Producto, Stock, MovimientoInventario, ProductoFavorito, Marca
from .serializers import CategoriaSerializer, SubcategoriaSerializer, ProductoSerializer, StockSerializer, MovimientoInventarioSerializer, ProductoFavoritoSerializer, MarcaSerializer
from rest_framework.permissions import IsAuthenticated
from .pagination import ProductoPagination
from rest_framework.decorators import action
from rest_framework.response import Response
from django.utils import timezone
from datetime import timedelta
# arriba del archivo
from recomendaciones.utils.similares import obtener_productos_similares
from usuarios.utils.bitacora_utils import registrar_bitacora
from django.db.models import Sum
class ProductoViewSet(viewsets.ModelViewSet):
    serializer_class = ProductoSerializer
    pagination_class = ProductoPagination
    permissions_classes = (IsAuthenticated)

    def perform_create(self, serializer):
        producto = serializer.save()
        registrar_bitacora(self.request, f"Creó el producto '{producto.nombre}'", modulo="Productos",
                           objeto_afectado=producto.nombre, referencia_id=str(producto.id))

    def perform_update(self, serializer):
        producto = serializer.save()
        registrar_bitacora(self.request, f"Actualizó el producto '{producto.nombre}'", modulo="Productos",
                           objeto_afectado=producto.nombre, referencia_id=str(producto.id))

    def perform_destroy(self, instance):
        registrar_bitacora(self.request, f"Eliminó el producto '{instance.nombre}'", modulo="Productos",
                           objeto_afectado=instance.nombre, referencia_id=str(instance.id))
        instance.delete()

    def get_queryset(self):
        queryset = (Producto.objects
                    .all()
                    .select_related('stock')
                    .prefetch_related('imagenes', 'subcategoria__categoria')
                    .select_related('marca')
                    .prefetch_related('modelos3d'))

        # -------- paginado por defecto según stock --------
        sin_stock = self.request.query_params.get('sin_stock')
        if self.action in ['list']:
            if sin_stock is None or sin_stock == '0':
                queryset = queryset.filter(stock__cantidad_actual__gt=0)
            elif sin_stock == '1':
                queryset = queryset.filter(stock__isnull=True)
            elif sin_stock == 'all':
                pass

        # -------- BUSCADOR SOLO POR NOMBRE --------
        q = self.request.query_params.get('q')  # <-- texto a buscar
        if q:
            queryset = queryset.filter(nombre__icontains=q)

        # -------- filtros adicionales existentes --------
        subcategoria_id = self.request.query_params.get('subcategoria')
        categoria_id = self.request.query_params.get('categoria')
        mas_vendidos = self.request.query_params.get('mas_vendidos')
        nuevo = self.request.query_params.get('nuevo')
        oferta = self.request.query_params.get('oferta')

        if subcategoria_id:
            queryset = queryset.filter(subcategoria_id=subcategoria_id)
        elif categoria_id:
            queryset = queryset.filter(subcategoria__categoria_id=categoria_id)

        if mas_vendidos:
            queryset = Producto.objects.annotate(
                total_vendidos=Sum('detalles_venta__cantidad')
            ).filter(total_vendidos__gt=0).order_by('-total_vendidos')[:10]

        if nuevo:
            hace_15_dias = timezone.now() - timedelta(days=15)
            queryset = queryset.filter(creado_en__gte=hace_15_dias).order_by('-creado_en')

        if oferta:
            ahora = timezone.now()
            queryset = queryset.filter(
                descuentos__activo=True,
                descuentos__campaña__activa=True,
                descuentos__campaña__fecha_inicio__lte=ahora,
                descuentos__campaña__fecha_fin__gte=ahora
            ).distinct()

        return queryset


    @action(detail=True, methods=["get"], url_path="similares")
    def similares(self, request, pk=None):
        try:
            producto = self.get_object()
            similares = obtener_productos_similares(producto)
            serializer = ProductoSerializer(similares, many=True, context={"request": request})
            return Response(serializer.data)
        except Exception as e:
            return Response({"error": str(e)}, status=400)


class CategoriaViewSet(viewsets.ModelViewSet):
    queryset = Categoria.objects.all()
    serializer_class = CategoriaSerializer

    def perform_create(self, serializer):
        cat = serializer.save()
        registrar_bitacora(self.request, f"Creó la categoría '{cat.nombre}'", modulo="Categorías",
                           objeto_afectado=cat.nombre)

    def perform_update(self, serializer):
        cat = serializer.save()
        registrar_bitacora(self.request, f"Actualizó la categoría '{cat.nombre}'", modulo="Categorías",
                           objeto_afectado=cat.nombre)

    def perform_destroy(self, instance):
        registrar_bitacora(self.request, f"Eliminó la categoría '{instance.nombre}'", modulo="Categorías",
                           objeto_afectado=instance.nombre)
        instance.delete()


class SubcategoriaViewSet(viewsets.ModelViewSet):
    queryset = Subcategoria.objects.all()
    serializer_class = SubcategoriaSerializer

    def perform_create(self, serializer):
        subcat = serializer.save()
        registrar_bitacora(self.request, f"Creó la subcategoría '{subcat.nombre}'", modulo="Subcategorías",
                           objeto_afectado=subcat.nombre, referencia_id=str(subcat.id))

    def perform_update(self, serializer):
        subcat = serializer.save()
        registrar_bitacora(self.request, f"Actualizó la subcategoría '{subcat.nombre}'", modulo="Subcategorías",
                           objeto_afectado=subcat.nombre, referencia_id=str(subcat.id))

    def perform_destroy(self, instance):
        registrar_bitacora(self.request, f"Eliminó la subcategoría '{instance.nombre}'", modulo="Subcategorías",
                           objeto_afectado=instance.nombre, referencia_id=str(instance.id))
        instance.delete()


class StockViewSet(viewsets.ModelViewSet):
    queryset = Stock.objects.select_related('producto').all()
    serializer_class = StockSerializer

    def perform_create(self, serializer):
        stock = serializer.save()
        registrar_bitacora(self.request, f"Registró stock inicial para '{stock.producto.nombre}'", modulo="Stock",
                           objeto_afectado=stock.producto.nombre, referencia_id=str(stock.producto.id))

    def perform_update(self, serializer):
        stock = serializer.save()
        registrar_bitacora(self.request, f"Actualizó el stock para '{stock.producto.nombre}'", modulo="Stock",
                           objeto_afectado=stock.producto.nombre, referencia_id=str(stock.producto.id))

    def perform_destroy(self, instance):
        registrar_bitacora(self.request, f"Eliminó el stock de '{instance.producto.nombre}'", modulo="Stock",
                           objeto_afectado=instance.producto.nombre, referencia_id=str(instance.producto.id))
        instance.delete()


class MovimientoInventarioViewSet(viewsets.ModelViewSet):
    queryset = MovimientoInventario.objects.all().order_by('-fecha_movimiento')
    serializer_class = MovimientoInventarioSerializer
    permission_classes = [IsAuthenticated]

    def perform_create(self, serializer):
        movimiento = serializer.save()
        registrar_bitacora(self.request, f"Registró un movimiento de inventario '{movimiento.tipo}'", modulo="Movimientos",
                           objeto_afectado=movimiento.producto.nombre, referencia_id=str(movimiento.producto.id),
                           detalle=f"{movimiento.cantidad} unidades - {movimiento.descripcion}")


class ProductoFavoritoViewSet(viewsets.ModelViewSet):
    serializer_class = ProductoFavoritoSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return ProductoFavorito.objects.filter(usuario=self.request.user)

class MarcaViewSet(viewsets.ModelViewSet):
    queryset = Marca.objects.all().order_by('-creado_en')
    serializer_class = MarcaSerializer
    permission_classes = [IsAuthenticated]

    def perform_create(self, serializer):
        marca = serializer.save()
        registrar_bitacora(self.request, f"Creó la marca '{marca.nombre}'", modulo="Marcas",
                           objeto_afectado=marca.nombre, referencia_id=str(marca.id))

    def perform_update(self, serializer):
        marca = serializer.save()
        registrar_bitacora(self.request, f"Actualizó la marca '{marca.nombre}'", modulo="Marcas",
                           objeto_afectado=marca.nombre, referencia_id=str(marca.id))

    def perform_destroy(self, instance):
        registrar_bitacora(self.request, f"Eliminó la marca '{instance.nombre}'", modulo="Marcas",
                           objeto_afectado=instance.nombre, referencia_id=str(instance.id))
        instance.delete()



# serializers.py (importa Modelo3D)
from .models import Categoria, Subcategoria, Producto, ImagenProducto, Stock, MovimientoInventario, ProductoFavorito, Marca, Modelo3D
from rest_framework import serializers

class Modelo3DSerializer(serializers.ModelSerializer):
    archivo_glb_url = serializers.SerializerMethodField(read_only=True)
    archivo_usdz_url = serializers.SerializerMethodField(read_only=True)
    poster_url = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Modelo3D
        fields = [
            "id", "producto", "nombre", "activo", "orden",
            "archivo_glb", "archivo_usdz", "poster",
            "archivo_glb_url", "archivo_usdz_url", "poster_url",
            "tamano_glb", "tamano_usdz",
            "ancho_cm", "alto_cm", "profundo_cm",
            "creado_en", "actualizado_en",
        ]
        read_only_fields = ["creado_en", "actualizado_en", "tamano_glb", "tamano_usdz"]

    def get_archivo_glb_url(self, obj):  return obj.archivo_glb_url
    def get_archivo_usdz_url(self, obj): return obj.archivo_usdz_url
    def get_poster_url(self, obj):       return obj.poster_url

    def validate(self, attrs):
        # Validación opcional de extensiones
        file_glb = self.context["request"].FILES.get("archivo_glb")
        file_usdz = self.context["request"].FILES.get("archivo_usdz")

        if file_glb and not file_glb.name.lower().endswith(".glb"):
            raise serializers.ValidationError("archivo_glb debe ser .glb")
        if file_usdz and not file_usdz.name.lower().endswith(".usdz"):
            raise serializers.ValidationError("archivo_usdz debe ser .usdz")
        return attrs

    def create(self, validated_data):
        instance = super().create(validated_data)
        # Guarda tamaños desde el request (si existen)
        req = self.context.get("request")
        if req:
            if f := req.FILES.get("archivo_glb"):
                instance.tamano_glb = f.size
            if f := req.FILES.get("archivo_usdz"):
                instance.tamano_usdz = f.size
            instance.save()
        return instance

    def update(self, instance, validated_data):
        instance = super().update(instance, validated_data)
        req = self.context.get("request")
        if req:
            if f := req.FILES.get("archivo_glb"):
                instance.tamano_glb = f.size
            if f := req.FILES.get("archivo_usdz"):
                instance.tamano_usdz = f.size
            instance.save()
        return instance
# views.py (importa Modelo3D y su serializer)
from .models import Categoria, Subcategoria, Producto, Stock, MovimientoInventario, ProductoFavorito, Marca, Modelo3D
from .serializers import (
    CategoriaSerializer, SubcategoriaSerializer, ProductoSerializer, StockSerializer,
    MovimientoInventarioSerializer, ProductoFavoritoSerializer, MarcaSerializer,
    Modelo3DSerializer
)
from rest_framework import viewsets
from rest_framework.permissions import IsAuthenticated
from usuarios.utils.bitacora_utils import registrar_bitacora
class Modelo3DViewSet(viewsets.ModelViewSet):
    queryset = (Modelo3D.objects
                .select_related("producto")
                .all()
                .order_by("orden", "-creado_en"))
    serializer_class = Modelo3DSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = ProductoPagination

    def perform_create(self, serializer):
        m = serializer.save()
        nombre = m.nombre
        prod = m.producto.nombre if m.producto_id else "-"
        registrar_bitacora(self.request, f"Subió modelo 3D '{nombre}'", modulo="Modelos3D",
                           objeto_afectado=prod, referencia_id=str(m.id))

    def perform_update(self, serializer):
        m = serializer.save()
        nombre = m.nombre
        prod = m.producto.nombre if m.producto_id else "-"
        registrar_bitacora(self.request, f"Actualizó modelo 3D '{nombre}'", modulo="Modelos3D",
                           objeto_afectado=prod, referencia_id=str(m.id))

    def perform_destroy(self, instance):
        prod = instance.producto.nombre if instance.producto_id else "-"
        registrar_bitacora(self.request, f"Eliminó modelo 3D '{instance.nombre}'", modulo="Modelos3D",
                           objeto_afectado=prod, referencia_id=str(instance.id))
        instance.delete()
