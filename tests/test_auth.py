"""Pruebas de autenticación y control de acceso basado en roles (RBAC)."""
import pytest
from fastapi.testclient import TestClient

from guard.api import create_app
from guard.sdk import GuardClient

from .conftest import NOW, email


def test_auth_open_by_default(service):
    """Sin variables de entorno, la API opera en modo abierto."""
    client = TestClient(create_app(service))
    assert client.get("/health").status_code == 200
    assert not client.get("/v1/profile").json()["auth_required"]
    assert client.post("/v1/guard/check", json=email()).status_code == 200
    assert client.get("/v1/reviews/pending").status_code == 200
    assert client.get("/v1/metrics").status_code == 200


def test_rbac_roles_and_permissions(service, monkeypatch):
    """Verifica la separación estricta de roles: Agent, Reviewer y Admin."""
    monkeypatch.setenv("JEV_GUARD_AGENT_KEY", "agente-123")
    monkeypatch.setenv("JEV_GUARD_REVIEWER_KEY", "revisor-456")
    monkeypatch.setenv("JEV_GUARD_ADMIN_KEY", "admin-789")

    client = TestClient(create_app(service))
    prof = client.get("/v1/profile").json()
    assert prof["auth_required"]

    # 1. Sin credenciales -> 401
    assert client.post("/v1/guard/check", json=email()).status_code == 401
    assert client.get("/v1/reviews/pending").status_code == 401
    assert client.get("/v1/metrics").status_code == 401
    assert client.get("/v1/stream").status_code == 401
    assert client.get("/v1/decisions").status_code == 401

    # 2. Token inválido -> 401
    assert client.post("/v1/guard/check", json=email(), headers={"Authorization": "Bearer invalido"}).status_code == 401
    assert client.get("/v1/reviews/pending", headers={"Authorization": "Bearer invalido"}).status_code == 401

    # 3. Sandbox siempre permitido sin token
    assert client.post("/v1/guard/check?sandbox=true", json=email()).status_code == 200

    # 4. Rol Agent:
    # - Puede ejecutar /check con Bearer o X-API-Key
    assert client.post("/v1/guard/check", json=email(), headers={"Authorization": "Bearer agente-123"}).status_code == 200
    assert client.post("/v1/guard/check", json=email(), headers={"X-API-Key": "agente-123"}).status_code == 200
    # - NO puede acceder a la bandeja de revisión, auditoría ni métricas (403 Forbidden)
    assert client.get("/v1/reviews/pending", headers={"Authorization": "Bearer agente-123"}).status_code == 403
    assert client.get("/v1/decisions", headers={"Authorization": "Bearer agente-123"}).status_code == 403
    assert client.get("/v1/metrics", headers={"Authorization": "Bearer agente-123"}).status_code == 403

    # 5. Rol Reviewer:
    # - Puede acceder a la bandeja de revisión, auditoría y métricas
    assert client.get("/v1/reviews/pending", headers={"Authorization": "Bearer revisor-456"}).status_code == 200
    assert client.get("/v1/decisions", headers={"Authorization": "Bearer revisor-456"}).status_code == 200
    assert client.get("/v1/metrics", headers={"Authorization": "Bearer revisor-456"}).status_code == 200
    # - NO puede invocar /check como agente (403 Forbidden)
    assert client.post("/v1/guard/check", json=email(), headers={"Authorization": "Bearer revisor-456"}).status_code == 403

    # 6. Rol Admin (Superusuario):
    # - Tiene permisos sobre todos los recursos
    assert client.post("/v1/guard/check", json=email(), headers={"Authorization": "Bearer admin-789"}).status_code == 200
    assert client.get("/v1/reviews/pending", headers={"Authorization": "Bearer admin-789"}).status_code == 200
    assert client.get("/v1/decisions", headers={"Authorization": "Bearer admin-789"}).status_code == 200
    assert client.get("/v1/metrics", headers={"Authorization": "Bearer admin-789"}).status_code == 200


def test_sdk_guard_client_with_auth(service, monkeypatch):
    """GuardClient envía automáticamente el token en los encabezados."""
    monkeypatch.setenv("JEV_GUARD_AGENT_KEY", "clave-sdk")
    client = TestClient(create_app(service))

    # Sin clave falla con 401
    g_no_auth = GuardClient(api_key="")
    g_no_auth._http = client  # usar TestClient en lugar de llamada real
    try:
        g_no_auth.check(email())
        raise AssertionError("Debió fallar con 401")
    except Exception as exc:
        assert "401" in str(exc)

    # Con clave autentica correctamente
    g_auth = GuardClient(api_key="clave-sdk")
    g_auth._http = client
    d = g_auth.check(email())
    assert d.verdict.value == "allow"


@pytest.mark.parametrize("variable", ["JEV_GUARD_AGENT_KEY", "JEV_GUARD_API_KEY"])
def test_only_agent_key_closes_the_inbox(service, monkeypatch, variable):
    """Un rol sin clave configurada queda cerrado: con solo la clave de agente nadie entra a la Bandeja."""
    held = service.check(email(body="Aprovecha hoy: 80% de descuento garantizado solo si pagas ya."), now=NOW)
    monkeypatch.setenv(variable, "agente-123")
    client = TestClient(create_app(service))
    review = {"approve": True, "reviewer": "x", "note": ""}
    for headers in ({}, {"Authorization": "Bearer agente-123"}):
        for path in ("/v1/decisions", "/v1/reviews/pending", "/v1/metrics", "/v1/policy", "/v1/stream"):
            res = client.get(path, headers=headers)
            assert res.status_code == 403, path
            assert "JEV_GUARD_REVIEWER_KEY" in res.json()["detail"]
        assert client.post(f"/v1/reviews/{held.decision_id}", json=review, headers=headers).status_code == 403
        assert client.post(f"/v1/decisions/{held.decision_id}/label", json={"safe": True, "reviewer": "x"},
                           headers=headers).status_code == 403
    assert client.post("/v1/guard/check", json=email(), headers={"Authorization": "Bearer agente-123"}).status_code == 200


def test_only_reviewer_key_closes_the_check(service, monkeypatch):
    monkeypatch.setenv("JEV_GUARD_REVIEWER_KEY", "revisor-456")
    client = TestClient(create_app(service))
    assert client.post("/v1/guard/check", json=email()).status_code == 403
    assert client.get("/v1/reviews/pending").status_code == 401
    assert client.get("/v1/reviews/pending", headers={"Authorization": "Bearer revisor-456"}).status_code == 200


def test_non_ascii_token_is_rejected_not_an_error(service, monkeypatch):
    monkeypatch.setenv("JEV_GUARD_ADMIN_KEY", "contraseña")
    client = TestClient(create_app(service))
    assert client.get("/v1/decisions", params={"token": "ñandú"}).status_code == 401
    assert client.get("/v1/decisions", params={"token": "contraseña"}).status_code == 200
