import asyncio
import hashlib
import hmac
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from collections.abc import Sequence
from typing import Any

import httpx
from fastapi import Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field, RootModel

from cloudon_admin_integration.admin_client import AdminPanelClient
from cloudon_admin_integration.cache import IntegrationCache, is_license_current, parse_date_or_none
from cloudon_admin_integration.config import IntegrationSettings, _normalize_prefix, settings
from cloudon_admin_integration.logs import log_context
from cloudon_admin_integration.security import ApiClientClaims, require_valid_api_client_token

logger = logging.getLogger(__name__)

_cache = IntegrationCache(settings)
_admin_client = AdminPanelClient(settings)


@dataclass(frozen=True)
class _ResolvedEntitlementScope:
    client_id: str | None
    company_id: str | None
    company_code: int
    domain: str
    branch_code: int | None
    session: dict[str, Any] | None


def get_settings() -> IntegrationSettings:
    return settings


def get_cache() -> IntegrationCache:
    return _cache


def get_admin_client() -> AdminPanelClient:
    return _admin_client


async def bootstrap_and_cache_client(
    client_id: str,
    client_secret: str,
    *,
    branch_code: str | None = None,
    module_code: str | None = None,
    cache: IntegrationCache | None = None,
    admin_client: AdminPanelClient | None = None,
) -> dict[str, Any]:
    cache_client = cache or _cache
    api_client = admin_client or _admin_client

    payload = await api_client.bootstrap_client_bundle(
        client_id=client_id,
        client_secret=client_secret,
        branch_code=branch_code,
        module_code=module_code,
    )

    # The panel publishes the namespace every middleware should use, so the fleet
    # shares one value instead of each service carrying its own REDIS_KEY_PREFIX.
    # A mismatch means the keys we just wrote are not the ones we will read, so
    # say so loudly: the operator needs to resync after changing it.
    published_prefix = _normalize_prefix(payload.get("redis_key_prefix"))
    if published_prefix and published_prefix != cache_client.cfg.redis_key_prefix:
        logger.warning(
            "Admin panel publishes redis prefix %r but this service is configured with %r. "
            "Entitlements cached under the old prefix will be ignored until a resync.",
            published_prefix,
            cache_client.cfg.redis_key_prefix,
        )

    records, client_session = api_client.normalize_bootstrap_bundle(payload)
    # The secret used to be kept in the session so an HS-signed token could be
    # verified against it. Nothing verifies signatures here any more, and a
    # cache that holds client secrets is a cache worth stealing.
    client_session.pop("client_secret", None)
    client_session.pop("verification_key", None)
    rebuild_info = await cache_client.rebuild(records, client_session=client_session)

    response = dict(payload)
    response["cache"] = rebuild_info
    response["records"] = len(records)
    return response


async def refresh_effective_config(
    module_code: str,
    *,
    branch_code: int | str | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
    cache: IntegrationCache | None = None,
    admin_client: AdminPanelClient | None = None,
) -> dict[str, Any]:
    cache_client = cache or _cache
    api_client = admin_client or _admin_client
    payload = await api_client.resolve_effective_config(
        client_id=client_id,
        client_secret=client_secret,
        module_code=module_code,
        branch_code=branch_code,
    )
    record = api_client._normalize_effective_config(payload.get("effective_config") or {})
    if not record:
        raise httpx.HTTPError("Effective config not found")
    await cache_client.upsert_effective_config(record)
    session_client_id = (client_id or settings.admin_panel_client_id or "").strip() or None
    session = await cache_client.get_client_session(session_client_id) if session_client_id else None
    if session is not None and payload.get("sync_cursor") is not None:
        session["sync_cursor"] = int(payload.get("sync_cursor") or 0)
        await cache_client.store_client_session(session)
    return record


async def reconcile_effective_configs(
    *,
    since_version: int | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
    cache: IntegrationCache | None = None,
    admin_client: AdminPanelClient | None = None,
) -> dict[str, Any]:
    cache_client = cache or _cache
    api_client = admin_client or _admin_client
    current_cursor = since_version if since_version is not None else await cache_client.get_sync_cursor()
    payload = await api_client.reconcile_effective_configs(
        client_id=client_id,
        client_secret=client_secret,
        since_version=current_cursor,
    )
    records = [
        record
        for item in (payload.get("effective_configs") or [])
        if isinstance(item, dict)
        if (record := api_client._normalize_effective_config(item))
    ]
    replaced = 0
    deleted = 0
    for record in records:
        if record.get("deleted"):
            await cache_client.delete_effective_config(
                record.get("domain"),
                record.get("company_code"),
                record.get("module_code"),
                record.get("branch_code"),
            )
            deleted += 1
            continue
        await cache_client.upsert_effective_config(record)
        replaced += 1
    sync_cursor = int(payload.get("sync_cursor") or current_cursor or 0)
    await cache_client.set_sync_cursor(sync_cursor)
    session_client_id = (client_id or settings.admin_panel_client_id or "").strip() or None
    session = await cache_client.get_client_session(session_client_id) if session_client_id else None
    if session is not None:
        session["sync_cursor"] = sync_cursor
        await cache_client.store_client_session(session)
    return {"replaced": replaced, "deleted": deleted, "cursor": sync_cursor, "records": len(records)}


class EntitlementLicenseContext(BaseModel):
    expiration_date: str | None = None
    status: str | None = None


class EntitlementContext(BaseModel):
    module: str
    license: EntitlementLicenseContext
    parameters: dict[str, Any] = Field(default_factory=dict)
    effective_config: dict[str, Any] = Field(default_factory=dict)

    company_id: str | None = Field(default=None, exclude=True)
    company_code: int | None = Field(default=None, exclude=True)
    company_name: str | None = Field(default=None, exclude=True)
    infrastructure_domain: str | None = Field(default=None, exclude=True)
    infrastructure_serial_num: str | None = Field(default=None, exclude=True)
    branch_code: int | None = Field(default=None, exclude=True)
    is_running: bool = Field(default=False, exclude=True)
    license_to_date: str | None = Field(default=None, exclude=True)
    state: str | None = Field(default=None, exclude=True)
    revoked_at: str | None = Field(default=None, exclude=True)
    version: int | None = Field(default=None, exclude=True)
    client_id: str | None = Field(default=None, exclude=True)
    claims: dict[str, Any] = Field(default_factory=dict, exclude=True)

    @property
    def module_code(self) -> str:
        return self.module

    @property
    def params(self) -> dict[str, Any]:
        return self.parameters


class EntitlementsContext(RootModel[list[EntitlementContext]]):
    @property
    def entitlements(self) -> list[EntitlementContext]:
        return self.root

    def __iter__(self):
        return iter(self.root)

    def __len__(self) -> int:
        return len(self.root)

    def __getitem__(self, item):
        return self.root[item]


def _to_int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _fail(status_code: int, reason: str, message: str) -> None:
    raise HTTPException(status_code=status_code, detail={"reason": reason, "message": message})


def _normalize_module_codes(value: str | Sequence[str] | None) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items = tuple(part.strip() for part in value.split(","))
    else:
        items = tuple(value)
    out: list[str] = []
    for item in items:
        for chunk in str(item).split(","):
            code = chunk.strip()
            if code and code not in out:
                out.append(code)
    return tuple(out)


def _safe_date_string(raw: Any) -> str | None:
    parsed = parse_date_or_none(raw)
    return parsed.isoformat() if parsed else None


def _normalize_public_license_status(record: dict[str, Any], license_to_date: str | None, cfg: IntegrationSettings) -> str:
    license_payload = record.get("license") if isinstance(record.get("license"), dict) else {}
    raw_status = str(license_payload.get("status") or record.get("state") or "").strip().lower() or None
    if record.get("revoked_at"):
        return "revoked"
    if not bool(record.get("is_running")):
        return "inactive"
    if not is_license_current(license_to_date, True, cfg.license_extension_days):
        return "expired"
    return raw_status or "active"


def _license_warning_message(days_left: int) -> str:
    suffix = "s" if days_left != 1 else ""
    return f"License about to expire in {days_left} day{suffix}"


def _is_root_effective_record(record: dict[str, Any]) -> bool:
    branch_code = record.get("branch_code")
    return branch_code in (None, "", 0, "0")


def _copy_params(record: dict[str, Any] | None) -> dict[str, Any]:
    params = (record or {}).get("params")
    return dict(params) if isinstance(params, dict) else {}


def _params_look_like_container(params: dict[str, Any]) -> bool:
    return isinstance(params.get("master"), dict) or isinstance(params.get("branches"), list)


def _parameter_container(params: dict[str, Any]) -> dict[str, Any]:
    if not _params_look_like_container(params):
        return {
            "mode": "BRANCHES",
            "master": dict(params),
            "branches": [],
        }
    return {
        **params,
        "mode": params.get("mode") or "BRANCHES",
        "master": params.get("master") if isinstance(params.get("master"), dict) else {},
        "branches": params.get("branches") if isinstance(params.get("branches"), list) else [],
    }


def _branch_code_matches(value: Any, branch_code: Any) -> bool:
    return _to_int_or_none(value) == _to_int_or_none(branch_code)


def _select_branch_parameters(params: dict[str, Any], branch_code: int | None) -> dict[str, Any]:
    if branch_code is None:
        return params
    container = _parameter_container(params)
    master = container.get("master") if isinstance(container.get("master"), dict) else {}
    branches = container.get("branches") if isinstance(container.get("branches"), list) else []
    for branch in branches:
        if not isinstance(branch, dict):
            continue
        if _branch_code_matches(branch.get("branch_code") or branch.get("branch"), branch_code):
            return dict(branch)
    return dict(master)


def _branch_sort_key(record: dict[str, Any]) -> tuple[int, str, str]:
    branch_code = _to_int_or_none(record.get("branch_code"))
    return (
        branch_code if branch_code is not None else 10**12,
        str(record.get("branch_code") or ""),
        str(record.get("branch_name") or ""),
    )


def _has_parameters_payload(params: Any) -> bool:
    if not isinstance(params, dict) or not params:
        return False
    if params.get("mode") != "BRANCHES":
        return bool(params)
    if isinstance(params.get("master"), dict) and bool(params.get("master")):
        return True
    branches = params.get("branches") if isinstance(params.get("branches"), list) else []
    metadata_keys = {"branch_id", "branch_code", "branch_name"}
    return any(bool(set(branch.keys()) - metadata_keys) for branch in branches if isinstance(branch, dict))


def _select_validation_record(records: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    if not records:
        return None
    roots = [record for record in records if _is_root_effective_record(record)]
    if roots:
        return sorted(roots, key=lambda item: int(item.get("version") or 0), reverse=True)[0]
    return sorted(records, key=lambda item: int(item.get("version") or 0), reverse=True)[0]


def _build_module_parameters_payload(anchor_record: dict[str, Any], records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    active_records = [record for record in records if not record.get("deleted")]
    root_record = _select_validation_record([record for record in active_records if _is_root_effective_record(record)])
    master = _copy_params(root_record or anchor_record)
    if _params_look_like_container(master):
        return master
    branch_records = [record for record in active_records if not _is_root_effective_record(record)]

    if not branch_records:
        return master

    branches: list[dict[str, Any]] = []
    for record in sorted(branch_records, key=_branch_sort_key):
        item = _copy_params(record)
        item["branch_id"] = record.get("branch_id")
        item["branch_code"] = _to_int_or_none(record.get("branch_code")) or record.get("branch_code")
        item["branch_name"] = record.get("branch_name")
        branches.append(item)

    return {
        "mode": "BRANCHES",
        "master": master,
        "branches": branches,
    }


def _validate_entitlement_record(
    request: Request,
    record: dict[str, Any],
    cfg: IntegrationSettings,
    *,
    check_params: bool = True,
) -> None:
    # Expiry comes first: a license past its end date (and the grace days) answers
    # license_expired whatever else the record says. The panel marks an expired
    # license as not running, so checking that first would hide the expiry.
    # Records with no end date keep the old order.
    license_to_date = record.get("license_to_date")
    if parse_date_or_none(license_to_date) and not is_license_current(
        license_to_date, True, cfg.license_extension_days
    ):
        _fail(403, "license_expired", "License has expired")
    if not bool(record.get("is_running")):
        _fail(403, "license_not_running", "License is not running")
    if not is_license_current(license_to_date, True, cfg.license_extension_days):
        _fail(403, "license_expired", "License has expired")
    if check_params and cfg.require_module_params and not _has_parameters_payload(record.get("params") or {}):
        _fail(403, "params_not_found", "Parameters not found for this module")
    license_date = parse_date_or_none(record.get("license_to_date"))
    if license_date:
        days_left = (license_date - datetime.now(timezone.utc).date()).days
        if 0 <= days_left <= cfg.license_expiry_warning_days:
            request.state.integration_message = _license_warning_message(days_left)


def _token_company_allow_list(claims: ApiClientClaims) -> set[int] | None:
    """Company codes a multi-tenant token may act for, or None if single-tenant.

    A token is multi-tenant only when the backend says so, via a `tenants` claim
    listing the permitted company codes. Anything else is bound to the single
    company in `company_code` and cannot be redirected by request headers.
    """
    raw = claims.raw.get("tenants") if isinstance(claims.raw, dict) else None
    if raw is None:
        return None
    if isinstance(raw, (str, int)):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set)):
        return None
    codes = {code for code in (_to_int_or_none(item) for item in raw) if code is not None}
    if claims.company_code is not None:
        codes.add(claims.company_code)
    return codes or None


def _note_log_scope(scope: _ResolvedEntitlementScope) -> None:
    """Tell the request's log records whose request this was. A no-op without wire_logging."""
    log_context(
        company_id=scope.company_id,
        branch_code=scope.branch_code,
        company_code=scope.company_code,
        domain=scope.domain,
    )


async def _resolve_entitlement_scope(
    request: Request,
    claims: ApiClientClaims,
    cache: IntegrationCache,
) -> _ResolvedEntitlementScope:
    header_domain = (request.headers.get("X-Infrastructure-Domain") or request.headers.get("X-Domain") or "").strip() or None
    header_company_code = _to_int_or_none(request.headers.get("X-Company-Code"))
    header_company_id = (request.headers.get("X-Company-Id") or "").strip() or None
    header_branch_code = _to_int_or_none(request.headers.get("X-Branch-Code"))
    session = await cache.get_client_session(claims.client_id) if claims.client_id else None

    token_company_id = str(claims.company_id).strip() if claims.company_id is not None else None

    # Tenant identity comes from the verified token, never from a header. The local
    # Redis holds every company this middleware has synced, and company_code + domain
    # are exactly what compose the cache key, so honouring a caller-supplied override
    # let an authenticated client read any other tenant's licences and parameters.
    #
    # Headers may still *select* within a token that is already scoped to more than
    # one tenant, and only to a value the token itself permits.
    allowed_company_codes = _token_company_allow_list(claims)

    if allowed_company_codes is not None:
        if header_company_code is not None and header_company_code not in allowed_company_codes:
            _fail(403, "company_not_permitted", "Requested company_code is not allowed by this token")
        company_code = header_company_code if header_company_code is not None else claims.company_code
        company_id = header_company_id or token_company_id
        domain = header_domain or claims.infrastructure_domain
    else:
        if header_company_code is not None and claims.company_code is not None and header_company_code != claims.company_code:
            _fail(403, "company_mismatch", "X-Company-Code does not match the authenticated token")
        if header_company_id and token_company_id and header_company_id != token_company_id:
            _fail(403, "company_mismatch", "X-Company-Id does not match the authenticated token")
        if header_domain and claims.infrastructure_domain and header_domain != claims.infrastructure_domain:
            _fail(403, "domain_mismatch", "X-Infrastructure-Domain does not match the authenticated token")
        company_id = token_company_id
        company_code = claims.company_code
        domain = claims.infrastructure_domain

    if session:
        company_id = company_id or str(session.get("company_id") or "").strip() or None
        if company_code is None:
            company_code = _to_int_or_none(session.get("company_code"))
        domain = domain or (session.get("infrastructure_domain") or None)

    if not company_id:
        _fail(403, "company_missing", "Could not resolve company_id from token/client session")
    if company_code is None:
        _fail(403, "company_code_missing", "Could not resolve company_code from token/session")
    if not domain:
        _fail(403, "domain_missing", "Could not resolve infrastructure domain from token/session")

    resolved = _ResolvedEntitlementScope(
        client_id=claims.client_id,
        company_id=company_id,
        company_code=company_code,
        domain=domain,
        branch_code=header_branch_code if header_branch_code is not None else claims.branch_code,
        session=session,
    )
    _note_log_scope(resolved)
    return resolved


async def _resolve_header_entitlement_scope(request: Request) -> _ResolvedEntitlementScope:
    header_domain = (
        request.headers.get("X-Infrastructure-Domain")
        or request.headers.get("X-Domain")
        or request.headers.get("domain")
        or ""
    ).strip() or None
    header_company_id = (request.headers.get("X-Company-Id") or "").strip() or None
    header_company_code = _to_int_or_none(request.headers.get("X-Company-Code") or request.headers.get("company"))
    header_branch_code = _to_int_or_none(request.headers.get("X-Branch-Code") or request.headers.get("branch"))

    if not header_domain:
        _fail(403, "domain_missing", "Could not resolve infrastructure domain from header")
    if header_company_code is None:
        _fail(403, "company_code_missing", "Could not resolve company_code from header")

    resolved = _ResolvedEntitlementScope(
        client_id=None,
        company_id=header_company_id,
        company_code=header_company_code,
        domain=header_domain,
        branch_code=header_branch_code,
        session=None,
    )
    _note_log_scope(resolved)
    return resolved


def _parse_iso_datetime(value: Any) -> datetime | None:
    if value in (None, "", "null"):
        return None
    raw = str(value).strip()
    if not raw:
        return None
    raw = raw.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    # Always return an aware UTC datetime. The previous version converted to local
    # time and stripped the tzinfo, then compared against a UTC clock — off by the
    # host's UTC offset, so on Europe/Athens the freshness window was wrong by two
    # or three hours depending on DST.
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _record_is_stale(record: dict[str, Any]) -> bool:
    """Whether a cached record has passed its freshness window.

    A record with no stale_at is treated as fresh: it predates the field, and
    refusing to serve it would mean falling back to the admin panel on every
    request, which is exactly what this check exists to avoid.
    """
    stale_at = _parse_iso_datetime(record.get("stale_at"))
    if stale_at is None:
        return False
    return stale_at <= datetime.now(timezone.utc)


def _scope_client_credentials(scope: _ResolvedEntitlementScope) -> tuple[str | None, str | None]:
    session = scope.session or {}
    client_id = (scope.client_id or session.get("client_id") or settings.admin_panel_client_id or "").strip() or None
    client_secret = (session.get("client_secret") or settings.admin_panel_client_secret or "").strip() or None
    return client_id, client_secret


async def _refresh_scope_record(
    scope: _ResolvedEntitlementScope,
    module_code: str,
    *,
    cache: IntegrationCache,
    admin_client: AdminPanelClient | None = None,
) -> dict[str, Any] | None:
    client_id, client_secret = _scope_client_credentials(scope)
    if not client_id or not client_secret:
        return None
    try:
        return await refresh_effective_config(
            module_code,
            branch_code=scope.branch_code,
            client_id=client_id,
            client_secret=client_secret,
            cache=cache,
            admin_client=admin_client,
        )
    except httpx.HTTPStatusError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            if scope.branch_code is not None:
                try:
                    return await refresh_effective_config(
                        module_code,
                        branch_code=None,
                        client_id=client_id,
                        client_secret=client_secret,
                        cache=cache,
                        admin_client=admin_client,
                    )
                except httpx.HTTPStatusError as fallback_exc:
                    if fallback_exc.response is not None and fallback_exc.response.status_code == 404:
                        return None
                    raise
            return None
        raise


async def _get_effective_record(
    scope: _ResolvedEntitlementScope,
    module_code: str,
    *,
    cache: IntegrationCache,
    admin_client: AdminPanelClient | None = None,
) -> dict[str, Any] | None:
    cached = await cache.get_entitlement(scope.domain, scope.company_code, module_code, scope.branch_code)

    # Redis is the read path. The backend pushes every change here over the sync
    # pipeline, so a present, fresh record is authoritative and needs no network
    # call. Previously this refreshed from the admin panel on *every* request and
    # only fell back to the cache when that failed, which put an HTTP round-trip
    # and a PBKDF2 credential verification in front of each end-user request and
    # made the middleware fail whenever the panel was slow.
    if cached is not None and not _record_is_stale(cached):
        return cached

    refreshable = bool((scope.session or {}).get("client_secret")) or bool(settings.admin_panel_client_secret)
    if not refreshable:
        return cached

    try:
        refreshed = await _refresh_scope_record(scope, module_code, cache=cache, admin_client=admin_client)
        if refreshed is not None:
            return refreshed
    except Exception as exc:
        logger.warning(
            "Runtime refresh failed for company=%s module=%s branch=%s: %s",
            scope.company_code,
            module_code,
            scope.branch_code,
            exc,
        )

    # A stale record still beats no answer: the entitlement it carries was valid
    # recently, and the alternative is refusing a request the customer has paid for.
    return cached


async def _reconcile_scope_cache(
    scope: _ResolvedEntitlementScope,
    *,
    cache: IntegrationCache,
    admin_client: AdminPanelClient | None = None,
) -> None:
    client_id, client_secret = _scope_client_credentials(scope)
    if not client_id or not client_secret:
        return
    since_version = _to_int_or_none((scope.session or {}).get("sync_cursor")) or None
    try:
        await reconcile_effective_configs(
            since_version=since_version,
            client_id=client_id,
            client_secret=client_secret,
            cache=cache,
            admin_client=admin_client,
        )
    except Exception as exc:
        logger.warning("Runtime reconcile failed for company=%s domain=%s: %s", scope.company_code, scope.domain, exc)


def _build_entitlement_context(record: dict[str, Any], *, scope: _ResolvedEntitlementScope, claims: ApiClientClaims, module_code: str, cfg: IntegrationSettings) -> EntitlementContext:
    license_to_date = _safe_date_string(record.get("license_to_date"))
    public_status = _normalize_public_license_status(record, license_to_date, cfg)
    parameters = _select_branch_parameters(record.get("params") or {}, scope.branch_code)
    return EntitlementContext(
        module=module_code,
        license=EntitlementLicenseContext(
            expiration_date=license_to_date,
            status=public_status,
        ),
        parameters=parameters,
        effective_config=record.get("effective_config") or {},
        company_id=str(record.get("company_id") or scope.company_id or ""),
        company_code=_to_int_or_none(record.get("company_code")) or scope.company_code,
        company_name=record.get("company_name") or claims.company_name,
        infrastructure_domain=record.get("domain") or scope.domain,
        infrastructure_serial_num=record.get("infrastructure_serial_num") or claims.infrastructure_serial_num,
        branch_code=_to_int_or_none(record.get("branch_code")) or scope.branch_code,
        is_running=bool(record.get("is_running")),
        license_to_date=license_to_date,
        state=record.get("state"),
        revoked_at=record.get("revoked_at"),
        version=_to_int_or_none(record.get("version")),
        client_id=claims.client_id,
        claims=claims.model_dump(),
    )


async def _load_cached_entitlements(
    cache: IntegrationCache,
    scope: _ResolvedEntitlementScope,
    *,
    module_codes: str | Sequence[str] | None = None,
    admin_client: AdminPanelClient | None = None,
) -> list[dict[str, Any]]:
    # No codes anywhere means no allow-list: read every module this company has
    # in the cache, rather than silently narrowing to the service's default one.
    codes = _normalize_module_codes(module_codes) or settings.app_module_codes
    if not codes:
        return await _load_all_cached_entitlements(cache, scope)
    records: list[dict[str, Any]] = []
    for code in codes:
        record = await _get_effective_record(scope, code, cache=cache, admin_client=admin_client)
        if record:
            records.append(record)
    return records


async def _load_all_cached_entitlements(
    cache: IntegrationCache,
    scope: _ResolvedEntitlementScope,
) -> list[dict[str, Any]]:
    """Every module cached for this company, whatever they are."""
    return await cache.list_entitlements(
        company_id=scope.company_id,
        company_code=scope.company_code,
        domain=scope.domain,
        branch_code=scope.branch_code,
    )


async def require_sync_key(
    request: Request,
    x_sync_key: str | None = Header(default=None, alias="X-Sync-Key"),
    x_sync_timestamp: str | None = Header(default=None, alias="X-Sync-Timestamp"),
    x_sync_signature: str | None = Header(default=None, alias="X-Sync-Signature"),
    cfg: IntegrationSettings = Depends(get_settings),
):
    if not cfg.sync_key:
        _fail(500, "sync_key_missing", "ADMIN_PANEL_SYNC_KEY or SYNC_KEY is not configured")
    if x_sync_key and x_sync_key != cfg.sync_key:
        _fail(401, "sync_key_invalid", "Invalid X-Sync-Key")
    if x_sync_timestamp and x_sync_signature:
        try:
            timestamp_value = int(x_sync_timestamp)
        except Exception:
            _fail(401, "sync_signature_invalid", "Invalid sync timestamp")
        now_ts = int(datetime.now(timezone.utc).timestamp())
        if abs(now_ts - timestamp_value) > 300:
            _fail(401, "sync_signature_expired", "Sync signature timestamp is too old")
        body = await request.body()
        digest = hmac.new(cfg.sync_key.encode("utf-8"), x_sync_timestamp.encode("utf-8") + b"." + body, hashlib.sha256)
        if not hmac.compare_digest(digest.hexdigest(), x_sync_signature):
            _fail(401, "sync_signature_invalid", "Invalid sync signature")
    elif x_sync_key != cfg.sync_key:
        _fail(401, "sync_key_invalid", "Invalid X-Sync-Key")


async def _require_module_entitlement(
    request: Request,
    claims: ApiClientClaims,
    cache: IntegrationCache,
    cfg: IntegrationSettings,
    *,
    module_code: str,
) -> EntitlementContext:
    token_module = claims.module_code
    if token_module and token_module not in {module_code, "*"}:
        _fail(403, "token_module_mismatch", "Token is not valid for this module")
    scope = await _resolve_entitlement_scope(request, claims, cache)
    record = await _get_effective_record(scope, module_code, cache=cache)
    if not record:
        _fail(403, "license_not_found", "No cached effective config found for company/module/branch")
    _validate_entitlement_record(request, record, cfg)
    return _build_entitlement_context(record, scope=scope, claims=claims, module_code=module_code, cfg=cfg)


async def _require_module_parameters_payload(
    request: Request,
    claims: ApiClientClaims,
    cache: IntegrationCache,
    cfg: IntegrationSettings,
    *,
    module_code: str,
) -> dict[str, Any]:
    token_module = claims.module_code
    if token_module and token_module not in {module_code, "*"}:
        _fail(403, "token_module_mismatch", "Token is not valid for this module")

    scope = await _resolve_entitlement_scope(request, claims, cache)
    record = await _get_effective_record(scope, module_code, cache=cache)
    records: list[dict[str, Any]] = []
    if scope.branch_code is None:
        records = await cache.list_entitlements(
            company_code=scope.company_code,
            domain=scope.domain,
            module_code=module_code,
        )
        record = record or _select_validation_record(records)

    if not record:
        _fail(403, "license_not_found", "No cached effective config found for company/module/branch")

    _validate_entitlement_record(request, record, cfg, check_params=False)
    if scope.branch_code is None:
        parameters = _build_module_parameters_payload(record, records or [record])
    else:
        parameters = _select_branch_parameters(record.get("params") or {}, scope.branch_code)

    if cfg.require_module_params and not _has_parameters_payload(parameters):
        _fail(403, "params_not_found", "Parameters not found for this module")
    return parameters


async def _require_header_module_entitlement(
    request: Request,
    cache: IntegrationCache,
    cfg: IntegrationSettings,
    *,
    module_code: str,
) -> EntitlementContext:
    scope = await _resolve_header_entitlement_scope(request)
    record = await _get_effective_record(scope, module_code, cache=cache)
    if not record:
        _fail(403, "license_not_found", "No cached effective config found for company/module/branch")
    _validate_entitlement_record(request, record, cfg)
    claims = ApiClientClaims(
        token_type="header",
        company_id=scope.company_id,
        company_code=scope.company_code,
        infrastructure_domain=scope.domain,
        branch_code=scope.branch_code,
        module_code=module_code,
        raw={"source": "headers"},
    )
    return _build_entitlement_context(record, scope=scope, claims=claims, module_code=module_code, cfg=cfg)


async def _require_header_module_parameters_payload(
    request: Request,
    cache: IntegrationCache,
    cfg: IntegrationSettings,
    *,
    module_code: str,
) -> dict[str, Any]:
    entitlement = await _require_header_module_entitlement(request, cache, cfg, module_code=module_code)
    parameters = entitlement.parameters
    if cfg.require_module_params and not _has_parameters_payload(parameters):
        _fail(403, "params_not_found", "Parameters not found for this module")
    return parameters


async def require_module_entitlement(
    request: Request,
    claims: ApiClientClaims = Depends(require_valid_api_client_token),
    cache: IntegrationCache = Depends(get_cache),
    cfg: IntegrationSettings = Depends(get_settings),
) -> EntitlementContext:
    return await _require_module_entitlement(request, claims, cache, cfg, module_code=cfg.app_module_code)


def require_module_entitlement_for(module_code: str):
    async def _dep(
        request: Request,
        claims: ApiClientClaims = Depends(require_valid_api_client_token),
        cache: IntegrationCache = Depends(get_cache),
        cfg: IntegrationSettings = Depends(get_settings),
    ) -> EntitlementContext:
        return await _require_module_entitlement(request, claims, cache, cfg, module_code=module_code)

    return _dep


async def require_module_parameters(
    request: Request,
    claims: ApiClientClaims = Depends(require_valid_api_client_token),
    cache: IntegrationCache = Depends(get_cache),
    cfg: IntegrationSettings = Depends(get_settings),
) -> dict[str, Any]:
    return await _require_module_parameters_payload(request, claims, cache, cfg, module_code=cfg.app_module_code)


def require_module_parameters_for(module_code: str):
    async def _dep(
        request: Request,
        claims: ApiClientClaims = Depends(require_valid_api_client_token),
        cache: IntegrationCache = Depends(get_cache),
        cfg: IntegrationSettings = Depends(get_settings),
    ) -> dict[str, Any]:
        return await _require_module_parameters_payload(request, claims, cache, cfg, module_code=module_code)

    return _dep


def require_header_module_entitlement_for(module_code: str):
    async def _dep(
        request: Request,
        cache: IntegrationCache = Depends(get_cache),
        cfg: IntegrationSettings = Depends(get_settings),
    ) -> EntitlementContext:
        return await _require_header_module_entitlement(request, cache, cfg, module_code=module_code)

    return _dep


def require_header_module_parameters_for(module_code: str):
    async def _dep(
        request: Request,
        cache: IntegrationCache = Depends(get_cache),
        cfg: IntegrationSettings = Depends(get_settings),
    ) -> dict[str, Any]:
        return await _require_header_module_parameters_payload(request, cache, cfg, module_code=module_code)

    return _dep


async def require_module_entitlements(
    request: Request,
    claims: ApiClientClaims = Depends(require_valid_api_client_token),
    cache: IntegrationCache = Depends(get_cache),
    cfg: IntegrationSettings = Depends(get_settings),
) -> EntitlementsContext:
    scope = await _resolve_entitlement_scope(request, claims, cache)
    records = await _load_cached_entitlements(cache, scope, module_codes=cfg.app_module_codes)
    return EntitlementsContext([
        _build_entitlement_context(record, scope=scope, claims=claims, module_code=str(record.get("module_code")), cfg=cfg)
        for record in records
    ])


async def require_all_module_entitlements(
    request: Request,
    claims: ApiClientClaims = Depends(require_valid_api_client_token),
    cache: IntegrationCache = Depends(get_cache),
    cfg: IntegrationSettings = Depends(get_settings),
) -> EntitlementsContext:
    scope = await _resolve_entitlement_scope(request, claims, cache)
    records = await cache.list_entitlements(company_code=scope.company_code, domain=scope.domain)
    return EntitlementsContext([
        _build_entitlement_context(record, scope=scope, claims=claims, module_code=str(record.get("module_code")), cfg=cfg)
        for record in records
    ])


def require_module_entitlements_for(module_codes: str | Sequence[str]):
    async def _dep(
        request: Request,
        claims: ApiClientClaims = Depends(require_valid_api_client_token),
        cache: IntegrationCache = Depends(get_cache),
        cfg: IntegrationSettings = Depends(get_settings),
    ) -> EntitlementsContext:
        scope = await _resolve_entitlement_scope(request, claims, cache)
        records = await _load_cached_entitlements(cache, scope, module_codes=module_codes)
        return EntitlementsContext([
            _build_entitlement_context(record, scope=scope, claims=claims, module_code=str(record.get("module_code")), cfg=cfg)
            for record in records
        ])

    return _dep


async def perform_full_sync(
    *,
    cache: IntegrationCache | None = None,
    admin_client: AdminPanelClient | None = None,
) -> dict[str, Any]:
    cache_client = cache or _cache
    api_client = admin_client or _admin_client
    if not settings.admin_panel_client_id or not settings.admin_panel_client_secret:
        raise httpx.HTTPError("ADMIN_PANEL_CLIENT_ID and ADMIN_PANEL_CLIENT_SECRET are required for bootstrap")
    payload = await bootstrap_and_cache_client(
        settings.admin_panel_client_id,
        settings.admin_panel_client_secret,
        cache=cache_client,
        admin_client=api_client,
    )
    return {
        "records": payload.get("records", 0),
        "module_code": settings.app_module_code,
        "module_codes": settings.app_module_codes,
        "cache": payload.get("cache", {}),
        "sync_cursor": payload.get("sync_cursor") or payload.get("cache", {}).get("cursor") or 0,
    }


_reconcile_task: "asyncio.Task[None] | None" = None


async def _reconcile_loop(interval: int) -> None:
    """Pull the delta since our cursor on a timer.

    Backend pushes keep the cache current in normal operation; this closes the gap
    when a delivery is lost entirely, and lets the request path stay on Redis. It
    is cheap because it is a delta, not a full reclone.
    """
    while True:
        try:
            await asyncio.sleep(interval)
            result = await reconcile_effective_configs()
            if result.get("replaced") or result.get("deleted"):
                logger.info("Background reconcile applied %s", result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Background reconcile failed: %s", exc)


async def startup_integration() -> None:
    global _reconcile_task
    await _cache.connect()
    if settings.sync_on_startup:
        try:
            result = await perform_full_sync()
            logger.info("Initial bootstrap sync complete: %s", result)
        except httpx.HTTPError as exc:
            logger.warning("Initial bootstrap sync skipped (admin panel unavailable): %s", exc)
        except Exception as exc:
            logger.warning("Initial bootstrap sync failed: %s", exc)

    interval = int(settings.reconcile_interval_seconds or 0)
    if interval > 0 and settings.admin_panel_client_id and settings.admin_panel_client_secret:
        _reconcile_task = asyncio.create_task(_reconcile_loop(interval))
        logger.info("Background reconcile every %ss", interval)


async def shutdown_integration() -> None:
    global _reconcile_task
    if _reconcile_task is not None:
        _reconcile_task.cancel()
        try:
            await _reconcile_task
        except (asyncio.CancelledError, Exception):
            pass
        _reconcile_task = None
    try:
        await _cache.disconnect()
    except Exception as exc:
        logger.warning("Error while closing integration Redis client: %s", exc)


async def get_effective_config(client_key: str | None, module_code: str, *, branch_code: int | None = None) -> dict[str, Any] | None:
    session = await _cache.get_client_session(client_key) if client_key else None
    if not session:
        return None
    record = await _cache.get_entitlement(session.get("infrastructure_domain"), session.get("company_code"), module_code, branch_code)
    return record.get("effective_config") if record else None


async def get_parameters(client_key: str | None, module_code: str, *, branch_code: int | None = None) -> dict[str, Any]:
    session = await _cache.get_client_session(client_key) if client_key else None
    if not session:
        return {}
    record = await _cache.get_entitlement(session.get("infrastructure_domain"), session.get("company_code"), module_code, branch_code)
    if not record:
        return {}
    return _select_branch_parameters(record.get("params") or {}, branch_code)


async def validate_license(client_key: str | None, module_code: str, *, branch_code: int | None = None) -> bool:
    session = await _cache.get_client_session(client_key) if client_key else None
    if not session:
        return False
    record = await _cache.get_entitlement(session.get("infrastructure_domain"), session.get("company_code"), module_code, branch_code)
    if not record:
        return False
    return bool(record.get("is_running")) and is_license_current(record.get("license_to_date"), True, settings.license_extension_days)
