"""Control de acceso basado en roles (RBAC) y autenticación para JEV Guard.

Roles:
- AGENT: solo puede evaluar acciones (POST /v1/guard/check) y consultar su estado.
- REVIEWER: puede gestionar la bandeja de revisión, etiquetar decisiones, escuchar el stream y ver métricas.
- ADMIN: acceso total a métricas, políticas, reset de base de datos y simulación de tráfico.

Configuración vía variables de entorno:
- JEV_GUARD_ADMIN_KEY: clave para rol de administrador.
- JEV_GUARD_REVIEWER_KEY: clave para rol de revisor humano.
- JEV_GUARD_AGENT_KEY / JEV_GUARD_API_KEY: clave para agentes de IA.

Si ninguna variable está definida, el sistema opera en modo abierto (desarrollo/demo local).
Basta con definir una para que todo lo protegido exija clave: un rol sin clave configurada
queda cerrado, no abierto. Con solo la clave de agente, nadie entra a la Bandeja.
"""
from __future__ import annotations

import os
import secrets
from enum import Enum
from typing import Callable

from fastapi import Header, HTTPException, Query, Request, status


class Role(str, Enum):
    AGENT = "agent"
    REVIEWER = "reviewer"
    ADMIN = "admin"


# Jerarquía de permisos: admin hereda reviewer y agent
ROLE_PERMISSIONS: dict[Role, set[Role]] = {
    Role.ADMIN: {Role.ADMIN, Role.REVIEWER, Role.AGENT},
    Role.REVIEWER: {Role.REVIEWER},
    Role.AGENT: {Role.AGENT},
}


KEY_VARIABLES: dict[Role, str] = {
    Role.ADMIN: "JEV_GUARD_ADMIN_KEY",
    Role.REVIEWER: "JEV_GUARD_REVIEWER_KEY",
    Role.AGENT: "JEV_GUARD_AGENT_KEY",
}


def get_configured_keys() -> dict[Role, str]:
    """Lee las claves configuradas desde el entorno."""
    admin_key = os.environ.get("JEV_GUARD_ADMIN_KEY", "").strip()
    reviewer_key = os.environ.get("JEV_GUARD_REVIEWER_KEY", "").strip()
    agent_key = (os.environ.get("JEV_GUARD_AGENT_KEY") or os.environ.get("JEV_GUARD_API_KEY", "")).strip()

    keys = {}
    if admin_key:
        keys[Role.ADMIN] = admin_key
    if reviewer_key:
        keys[Role.REVIEWER] = reviewer_key
    if agent_key:
        keys[Role.AGENT] = agent_key
    return keys


def is_auth_required() -> bool:
    """Verifica si al menos una clave de autenticación está configurada."""
    return bool(get_configured_keys())


def extract_token(
    authorization: str | None = Header(None),
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    token: str | None = Query(None),
) -> str | None:
    """Extrae el token desde encabezados Authorization, X-API-Key o parámetro de query ?token=."""
    if authorization:
        auth = authorization.strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return auth
    if x_api_key:
        return x_api_key.strip()
    if token:
        return token.strip()
    return None


def authenticate_token(token: str | None) -> Role | None:
    """Identifica el rol asignado a un token usando comparación en tiempo constante."""
    if not token:
        return None

    configured = get_configured_keys()
    for role, key in configured.items():
        # En bytes: compare_digest rechaza textos con caracteres fuera de ASCII, como una ñ.
        if secrets.compare_digest(token.encode(), key.encode()):
            return role
    return None


def require_role(*required_roles: Role, allow_sandbox: bool = False) -> Callable:
    """Genera una dependencia FastAPI que exige uno de los roles requeridos.

    Sin ninguna clave configurada, permite el acceso libre. Con al menos una, cierra por defecto:
    si ninguna clave configurada cubre los roles requeridos, responde 403 a todos.
    Si allow_sandbox=True y sandbox=true en query, permite el acceso sin clave.
    """
    def dependency(
        request: Request,
        sandbox: bool = Query(False),
        authorization: str | None = Header(None),
        x_api_key: str | None = Header(None, alias="X-API-Key"),
        token: str | None = Query(None),
    ) -> Role | None:
        if allow_sandbox and sandbox:
            return None

        configured = get_configured_keys()
        if not configured:
            # Modo abierto / local sin claves definidas
            return None

        if not any(ROLE_PERMISSIONS[role] & set(required_roles) for role in configured):
            # Ninguna clave configurada da acceso a este recurso: pedir una no serviría de nada.
            variables = " o ".join(KEY_VARIABLES[r] for r in dict.fromkeys((*required_roles, Role.ADMIN)))
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Recurso cerrado: el servidor no tiene configurada una clave que lo habilite. Define {variables}.",
            )

        extracted = extract_token(authorization, x_api_key, token)
        if not extracted:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Autenticación requerida para acceder a este recurso. Roles permitidos: {', '.join(r.value for r in required_roles)}.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        caller_role = authenticate_token(extracted)
        if not caller_role:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Clave de autenticación inválida.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # Verificar si los permisos del rol del llamante cubren al menos uno de los requeridos
        caller_permissions = ROLE_PERMISSIONS.get(caller_role, set())
        if any(req in caller_permissions for req in required_roles):
            return caller_role

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Permisos insuficientes. Rol '{caller_role.value}' no tiene autorización para esta acción.",
        )

    return dependency
