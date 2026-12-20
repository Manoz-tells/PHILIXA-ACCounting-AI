from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import secrets
from unittest.mock import AsyncMock, MagicMock, patch

from arq.jobs import JobStatus
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.arq import register_job_owner
from app.core.config import Settings, get_settings, validate_production_settings
from app.models.auth_tokens import PasswordResetToken
from app.models.organization import Organization
from app.models.organization_membership import OrganizationMembership
from app.models.user import User
from app.models.user_session import UserSession
from app.models.workspace_invite import WorkspaceInvite
from tests.conftest import (
    MockRedisClient,
    create_test_token,
    generate_test_csrf_token,
    hash_password,
)


def _auth_cookies(
    client: httpx.AsyncClient,
    *,
    user_id: str,
    org_id: str,
    role: str = "owner",
    session_id: str | None = None,
) -> None:
    access_token = create_test_token(
        user_id=user_id,
        org_id=org_id,
        role=role,
        session_id=session_id,
        token_type="access",
    )
    csrf_token = generate_test_csrf_token()
    client.cookies.set("access_token", access_token)
    client.cookies.set("csrf_token", csrf_token)
    client.headers["X-CSRF-Token"] = csrf_token


@pytest.mark.asyncio
class TestSecurityHardeningPhase1:
    async def test_removed_member_cannot_access_old_org_via_other_org_membership(
        self,
        async_client: httpx.AsyncClient,
        async_db_session: AsyncSession,
    ) -> None:
        org_a = Organization(id="org_sec_a", name="Org Sec A", slug="org-sec-a", workspace_type="company")
        org_b = Organization(id="org_sec_b", name="Org Sec B", slug="org-sec-b", workspace_type="company")
        user = User(
            id="usr_sec_removed",
            email="removed@sec.test",
            hashed_password=hash_password("Pass123!"),
            is_verified=True,
            is_active=True,
        )
        # Active owner in Org B, but NO active membership in Org A
        mem_b = OrganizationMembership(user_id=user.id, organization_id=org_b.id, role="owner", status="active")
        mem_a_removed = OrganizationMembership(user_id=user.id, organization_id=org_a.id, role="member", status="removed")
        async_db_session.add_all([org_a, org_b, user, mem_b, mem_a_removed])
        await async_db_session.commit()

        _auth_cookies(async_client, user_id=user.id, org_id=org_a.id, role="owner", session_id="test-sess-removed")
        resp = await async_client.get("/api/v1/clients")
        assert resp.status_code == 401

    async def test_deleted_real_session_rejected_fail_closed(
        self,
        async_client: httpx.AsyncClient,
        async_db_session: AsyncSession,
    ) -> None:
        org = Organization(id="org_sec_sess", name="Org Sess", slug="org-sec-sess", workspace_type="company")
        user = User(
            id="usr_sec_sess",
            email="sess@sec.test",
            hashed_password=hash_password("Pass123!"),
            is_verified=True,
            is_active=True,
        )
        mem = OrganizationMembership(user_id=user.id, organization_id=org.id, role="owner", status="active")
        async_db_session.add_all([org, user, mem])
        await async_db_session.commit()

        _auth_cookies(async_client, user_id=user.id, org_id=org.id, role="owner", session_id="sess_deleted_123")
        resp = await async_client.get("/api/v1/clients")
        assert resp.status_code == 401

    async def test_dev_api_key_blocked_in_production(
        self,
        async_client: httpx.AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("PHILIXA_ENV", "production")
        monkeypatch.setenv("PHILIXA_JWT_SECRET", "prod-test-key-" + ("a" * 32))
        monkeypatch.setenv("PHILIXA_MINIO_SECRET_KEY", "strong-minio-secret-value")
        get_settings.cache_clear()
        try:
            async_client.cookies.clear()
            resp = await async_client.get("/api/v1/clients", headers={"X-API-Key": "dev-api-key"})
            assert resp.status_code == 401
        finally:
            get_settings.cache_clear()

    def test_validate_production_settings_rejects_weak_secrets_and_missing_whatsapp_secret(self) -> None:
        base_kwargs = dict(
            app_name="PHILIXA",
            app_version="1.0.0",
            database_url="postgresql+asyncpg://user:pass@localhost:5432/db",
            redis_url="redis://localhost:6379/0",
            api_key="",
            demo_api_key="",
            ai_provider="groq",
            ai_model="test",
            ai_api_key="key",
            ai_base_url="",
            ai_timeout_seconds=20,
            ai_economy_provider="groq",
            ai_economy_model="test",
            ai_review_provider="gemini",
            ai_review_model="test",
            groq_api_key="key",
            gemini_api_key="key",
            notification_mode="whatsapp",
            smtp_hostname="smtp.gmail.com",
            smtp_port=587,
            smtp_username="notifications@philixa.com",
            smtp_password="prod_password",
            smtp_use_tls=True,
            smtp_from_address="no-reply@philixa.com",
            whatsapp_phone_number_id="",
            whatsapp_business_account_id="",
            whatsapp_access_token="",
            whatsapp_verify_token="",
            prompt_version="v1",
            raw_notes_max_chars=10000,
            client_name_max_chars=120,
            commitment_description_max_chars=500,
            client_auto_match_threshold=0.85,
            client_auto_create_threshold=0.80,
            due_date_threshold=0.75,
            skip_startup_checks=False,
            embedding_model="BAAI/bge-m3",
            minio_url="localhost:9000",
            minio_access_key="minio",
            minio_secret_key="philixa_secret",
            minio_bucket_name="bucket",
            retain_audio_files=False,
            hf_token="",
            jwt_secret="super-secret-test-key-minimum-32-chars-long-12345",
            cookie_secure=True,
            allowed_origins="",
            app_env="production",
            philixa_env="production",
            whatsapp_app_secret="",
        )
        violations = validate_production_settings(Settings(**base_kwargs))
        joined = " | ".join(violations)
        assert "JWT_SECRET" in joined
        assert "ALLOWED_ORIGINS" in joined
        assert "PHILIXA_MINIO_SECRET_KEY" in joined
        assert "WHATSAPP_APP_SECRET" in joined

    async def test_reset_password_token_is_cryptographic_and_invalidates_prior_tokens(
        self,
        async_client: httpx.AsyncClient,
        async_db_session: AsyncSession,
    ) -> None:
        user = User(
            id="usr_sec_reset",
            email="reset.sec@test.com",
            hashed_password=hash_password("OldPass123!"),
            is_verified=True,
            is_active=True,
        )
        async_db_session.add(user)
        await async_db_session.commit()

        captured_tokens: list[str] = []

        async def _capture_reset_email(recipient: str, raw_token: str, adapter=None) -> None:
            captured_tokens.append(raw_token)

        with patch("app.api.v1.routes_auth.send_reset_password_email", side_effect=_capture_reset_email):
            r1 = await async_client.post("/api/v1/auth/forgot-password", json={"email": user.email})
            r2 = await async_client.post("/api/v1/auth/forgot-password", json={"email": user.email})

        assert r1.status_code == 200
        assert r2.status_code == 200
        assert len(captured_tokens) == 2
        token1, token2 = captured_tokens
        assert len(token1) >= 32
        assert len(token2) >= 32
        assert token1 != token2

        rows = (
            await async_db_session.execute(
                select(PasswordResetToken)
                .where(PasswordResetToken.user_id == user.id)
                .order_by(PasswordResetToken.created_at.asc())
            )
        ).scalars().all()
        assert len(rows) == 2
        h1 = hashlib.sha256(token1.encode("utf-8")).hexdigest()
        token1_row = next(r for r in rows if r.token_hash == h1)
        assert token1_row.used_at is not None

        bad_reset = await async_client.post(
            "/api/v1/auth/reset-password",
            json={"token": token1, "new_password": "NewStrongPassword1!"},
        )
        assert bad_reset.status_code == 400

        good_reset = await async_client.post(
            "/api/v1/auth/reset-password",
            json={"token": token2, "new_password": "NewStrongPassword1!"},
        )
        assert good_reset.status_code == 200

    async def test_google_login_rejects_unverified_email_and_inactive_user(
        self,
        async_client: httpx.AsyncClient,
        async_db_session: AsyncSession,
    ) -> None:
        with patch(
            "app.api.v1.routes_auth.id_token.verify_oauth2_token",
            return_value={"email": "unverified@sec.test", "email_verified": False},
        ):
            r_unverified = await async_client.post("/api/v1/auth/google", json={"id_token": "fake-google-token"})
            assert r_unverified.status_code == 401

        org = Organization(id="org_sec_g", name="Org G", slug="org-sec-g", workspace_type="company")
        inactive_user = User(
            id="usr_sec_g_inactive",
            email="inactive@sec.test",
            hashed_password=hash_password("Pass123!"),
            is_verified=True,
            is_active=False,
        )
        mem = OrganizationMembership(user_id=inactive_user.id, organization_id=org.id, role="owner", status="active")
        async_db_session.add_all([org, inactive_user, mem])
        await async_db_session.commit()

        with patch(
            "app.api.v1.routes_auth.id_token.verify_oauth2_token",
            return_value={"email": "inactive@sec.test", "email_verified": True},
        ):
            r_inactive = await async_client.post("/api/v1/auth/google", json={"id_token": "fake-google-token"})
            assert r_inactive.status_code == 401

    async def test_admin_cannot_invite_owner_and_invite_accept_requires_matching_email(
        self,
        async_client: httpx.AsyncClient,
        async_db_session: AsyncSession,
    ) -> None:
        org = Organization(id="org_sec_inv", name="Org Inv", slug="org-sec-inv", workspace_type="company")
        admin_user = User(
            id="usr_sec_admin",
            email="admin@sec.test",
            hashed_password=hash_password("Pass123!"),
            is_verified=True,
            is_active=True,
        )
        other_user = User(
            id="usr_sec_other",
            email="wrong@sec.test",
            hashed_password=hash_password("Pass123!"),
            is_verified=True,
            is_active=True,
        )
        mem_admin = OrganizationMembership(user_id=admin_user.id, organization_id=org.id, role="admin", status="active")
        raw_inv = secrets.token_urlsafe(32)
        invite = WorkspaceInvite(
            id=secrets.token_hex(16),
            organization_id=org.id,
            invited_email="intended@sec.test",
            role="member",
            token_hash=hashlib.sha256(raw_inv.encode("utf-8")).hexdigest(),
            invited_by_user_id=admin_user.id,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        )
        async_db_session.add_all([org, admin_user, other_user, mem_admin, invite])
        await async_db_session.commit()

        _auth_cookies(async_client, user_id=admin_user.id, org_id=org.id, role="admin", session_id="test-sess-admin")
        r_escalate = await async_client.post(
            "/api/v1/workspaces/invite",
            json={"email": "accomplice@sec.test", "role": "owner"},
        )
        assert r_escalate.status_code == 403

        _auth_cookies(async_client, user_id=other_user.id, org_id=org.id, role="member", session_id="test-sess-other")
        r_hijack = await async_client.post(
            "/api/v1/workspaces/invite/accept",
            json={"token": raw_inv},
        )
        assert r_hijack.status_code == 403

    async def test_workspace_switch_omits_access_token_in_json(
        self,
        async_client: httpx.AsyncClient,
        async_db_session: AsyncSession,
    ) -> None:
        org1 = Organization(id="org_sw_1", name="SW 1", slug="sw-1", workspace_type="company")
        org2 = Organization(id="org_sw_2", name="SW 2", slug="sw-2", workspace_type="company")
        user = User(
            id="usr_sw_1",
            email="sw@sec.test",
            hashed_password=hash_password("Pass123!"),
            is_verified=True,
            is_active=True,
        )
        mem1 = OrganizationMembership(user_id=user.id, organization_id=org1.id, role="owner", status="active")
        mem2 = OrganizationMembership(user_id=user.id, organization_id=org2.id, role="member", status="active")
        sess = UserSession(
            id="sess_sw_1",
            user_id=user.id,
            organization_id=org1.id,
            refresh_token_hash="hash_sw",
            expires_at=datetime.now(timezone.utc) + timedelta(days=7),
        )
        async_db_session.add_all([org1, org2, user, mem1, mem2, sess])
        await async_db_session.commit()

        _auth_cookies(async_client, user_id=user.id, org_id=org1.id, role="owner", session_id=sess.id)
        resp = await async_client.post("/api/v1/workspaces/switch", json={"organization_id": org2.id})
        assert resp.status_code == 200
        assert resp.json().get("access_token") is None

    async def test_vapi_endpoints_fail_closed_when_secrets_unset(
        self,
        async_client: httpx.AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("VAPI_WEBHOOK_SECRET", raising=False)
        monkeypatch.delenv("PHILIXA_VAPI_WEBHOOK_SECRET", raising=False)
        monkeypatch.delenv("VAPI_CUSTOM_LLM_SECRET", raising=False)
        monkeypatch.delenv("PHILIXA_VAPI_CUSTOM_LLM_SECRET", raising=False)
        get_settings.cache_clear()
        try:
            r_webhook = await async_client.post("/api/v1/vapi/webhook", json={"type": "status-update"})
            assert r_webhook.status_code == 503

            r_llm = await async_client.post("/api/v1/vapi/chat/completions", json={"messages": [], "stream": False})
            assert r_llm.status_code == 503
        finally:
            get_settings.cache_clear()

    async def test_whatsapp_webhook_requires_valid_hmac_signature(
        self,
        async_client: httpx.AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        secret = "meta_app_secret_for_testing_123"
        monkeypatch.setenv("WHATSAPP_APP_SECRET", secret)
        get_settings.cache_clear()
        try:
            body_bytes = json.dumps({"entry": []}).encode("utf-8")

            r_missing = await async_client.post(
                "/api/v1/webhooks/whatsapp",
                content=body_bytes,
                headers={"Content-Type": "application/json"},
            )
            assert r_missing.status_code == 401

            r_invalid = await async_client.post(
                "/api/v1/webhooks/whatsapp",
                content=body_bytes,
                headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=" + ("0" * 64)},
            )
            assert r_invalid.status_code == 403

            valid_sig = "sha256=" + hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
            r_valid = await async_client.post(
                "/api/v1/webhooks/whatsapp",
                content=body_bytes,
                headers={"Content-Type": "application/json", "X-Hub-Signature-256": valid_sig},
            )
            assert r_valid.status_code == 200
        finally:
            get_settings.cache_clear()

    async def test_jobs_endpoint_blocks_cross_tenant_idor(
        self,
        async_client: httpx.AsyncClient,
        async_db_session: AsyncSession,
        mock_redis: MockRedisClient,
    ) -> None:
        org_a = Organization(id="org_job_a", name="Job Org A", slug="job-org-a", workspace_type="company")
        org_b = Organization(id="org_job_b", name="Job Org B", slug="job-org-b", workspace_type="company")
        user_a = User(id="usr_job_a", email="joba@sec.test", hashed_password=hash_password("Pass123!"), is_verified=True, is_active=True)
        user_b = User(id="usr_job_b", email="jobb@sec.test", hashed_password=hash_password("Pass123!"), is_verified=True, is_active=True)
        mem_a = OrganizationMembership(user_id=user_a.id, organization_id=org_a.id, role="owner", status="active")
        mem_b = OrganizationMembership(user_id=user_b.id, organization_id=org_b.id, role="owner", status="active")
        async_db_session.add_all([org_a, org_b, user_a, user_b, mem_a, mem_b])
        await async_db_session.commit()

        job_id = "job_sec_org_a_1"
        await register_job_owner(mock_redis, job_id, org_a.id, user_a.id)

        mock_job = MagicMock()
        mock_job.status = AsyncMock(return_value=JobStatus.queued)

        with patch("app.api.v1.routes_jobs.get_arq_pool", return_value=mock_redis), \
             patch("app.api.v1.routes_jobs.Job", return_value=mock_job):
            _auth_cookies(async_client, user_id=user_b.id, org_id=org_b.id, role="owner", session_id="test-sess-jobb")
            r_idor = await async_client.get(f"/api/v1/jobs/{job_id}")
            assert r_idor.status_code == 404

            _auth_cookies(async_client, user_id=user_a.id, org_id=org_a.id, role="owner", session_id="test-sess-joba")
            r_owner = await async_client.get(f"/api/v1/jobs/{job_id}")
            assert r_owner.status_code == 200
            assert r_owner.json()["job_id"] == job_id

    async def test_security_headers_present_and_health_exempt(
        self,
        async_client: httpx.AsyncClient,
    ) -> None:
        resp = await async_client.get("/health")
        assert resp.status_code == 200
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert resp.headers.get("X-Frame-Options") == "DENY"
        assert resp.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
        assert "Content-Security-Policy" in resp.headers
        assert "object-src 'none'" in resp.headers["Content-Security-Policy"]
