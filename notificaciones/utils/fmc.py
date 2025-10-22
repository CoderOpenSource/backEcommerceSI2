# notificaciones/utils/fcm.py
from __future__ import annotations

from typing import Iterable, Dict, Any, List, Tuple
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import transaction
from django.utils import timezone

from firebase_admin import messaging

from notificaciones.models import Notificacion

# Asegúrate de que Firebase Admin esté inicializado:
# Si tienes tu init en notificaciones/firebase_init.py, impórtalo aquí:
# from notificaciones import firebase_init  # noqa: F401

User = get_user_model()

# ===== Helpers internos =====

def _chunked(seq: List[str], n: int) -> Iterable[List[str]]:
    for i in range(0, len(seq), n):
        yield seq[i:i+n]

def _is_invalid_token_error(exc: Exception) -> bool:
    """
    Detecta errores típicos de token inválido/no registrado.
    """
    s = repr(exc)
    s_lower = s.lower()
    return (
        "notregistered" in s_lower
        or "unregistered" in s_lower
        or "registration-token-not-registered" in s_lower
        or "mismatch" in s_lower
        or "invalid-argument" in s_lower
    )

def _build_notification(title: str, body: str, data: Dict[str, Any] | None = None):
    return messaging.Notification(title=title, body=body), {k: str(v) for k, v in (data or {}).items()}

# ===== Creación en BD =====

def create_db_notification(user: User, title: str, body: str) -> Notificacion:
    """
    Crea una fila en la tabla Notificacion (sin enviar push).
    """
    return Notificacion.objects.create(
        usuario=user,
        titulo=title[:100],  # respeta el max_length
        mensaje=body,
        leido=False,
    )

def bulk_create_db_notifications(users: Iterable[User], title: str, body: str) -> List[Notificacion]:
    """
    Crea notificaciones en BD para muchos usuarios (bulk_create).
    """
    now = timezone.now()
    objs = [
        Notificacion(
            usuario=u,
            titulo=title[:100],
            mensaje=body,
            leido=False,
            fecha_creacion=now
        )
        for u in users
    ]
    return Notificacion.objects.bulk_create(objs, ignore_conflicts=False, batch_size=1000)

# ===== Envíos FCM =====

def send_push_to_user(user: User, title: str, body: str, data: Dict[str, Any] | None = None, save_db: bool = True) -> Dict[str, Any]:
    """
    Envía una notificación a UN usuario (si tiene fcm_token).
    Si save_db=True, también crea el registro en Notificacion.
    Si el token es inválido, lo limpia.
    """
    token = getattr(user, "fcm_token", None)
    if not token:
        return {"ok": False, "error": "Usuario sin fcm_token"}

    notif, data_dict = _build_notification(title, body, data)
    message = messaging.Message(
        token=token,
        notification=notif,
        data=data_dict,
        android=messaging.AndroidConfig(
            priority="high",
            notification=messaging.AndroidNotification(channel_id="default")
        ),
    )

    try:
        message_id = messaging.send(message, dry_run=False)
        if save_db:
            create_db_notification(user, title, body)
        return {"ok": True, "message_id": message_id}
    except Exception as e:
        # Limpia tokens inválidos
        if _is_invalid_token_error(e):
            with transaction.atomic():
                User.objects.filter(id=user.id, fcm_token=token).update(fcm_token=None)
        return {"ok": False, "error": str(e)}

def send_push_to_users(users: Iterable[User], title: str, body: str, data: Dict[str, Any] | None = None, save_db: bool = True) -> Dict[str, Any]:
    """
    Envía notificaciones a una lista de usuarios (máx 500 por batch FCM).
    - Solo envía a quienes tengan fcm_token.
    - Limpia tokens inválidos.
    - Crea filas en Notificacion si save_db=True (bulk).
    """
    # Filtra con token
    users = list({u for u in users if getattr(u, "fcm_token", None)})
    if not users:
        return {"success": 0, "failure": 0, "total": 0}

    # Crea BD primero (opcional)
    if save_db:
        bulk_create_db_notifications(users, title, body)

    tokens = [u.fcm_token for u in users if u.fcm_token]
    notif, data_dict = _build_notification(title, body, data)

    success = 0
    failure = 0
    invalid_token_ids: List[int] = []

    for batch in _chunked(tokens, 500):
        message = messaging.MulticastMessage(
            tokens=batch,
            notification=notif,
            data=data_dict,
            android=messaging.AndroidConfig(priority="high"),
        )
        resp = messaging.send_multicast(message, dry_run=False)
        success += resp.success_count
        failure += resp.failure_count

        # Limpia tokens inválidos detectados por índice
        for idx, r in enumerate(resp.responses):
            if r.exception and _is_invalid_token_error(r.exception):
                bad_token = batch[idx]
                # Busca usuario(s) con ese token
                for u in users:
                    if u.fcm_token == bad_token:
                        invalid_token_ids.append(u.id)

    if invalid_token_ids:
        with transaction.atomic():
            (User.objects
                 .filter(id__in=invalid_token_ids)
                 .update(fcm_token=None))

    return {"success": success, "failure": failure, "total": len(tokens)}

def send_push_to_all_clients(title: str, body: str, data: Dict[str, Any] | None = None, only_active: bool = True, save_db: bool = True) -> Dict[str, Any]:
    """
    Broadcast a todos los usuarios con rol 'Cliente' y fcm_token no nulo.
    - only_active=True: si tu modelo tiene 'activo', filtra solo activos.
    - Crea Notificacion en BD por usuario (save_db).
    """
    qs = User.objects.filter(
        groups__name="Cliente",
        fcm_token__isnull=False
    )
    if only_active and hasattr(User, "activo"):
        qs = qs.filter(activo=True)

    qs = qs.distinct().only("id", "fcm_token")  # optimiza selección

    users = list(qs)
    return send_push_to_users(users, title, body, data=data, save_db=save_db)
