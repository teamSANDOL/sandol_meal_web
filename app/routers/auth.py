"""Authentication routes for sandol_meal_web."""

import secrets

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from app.config import Config, logger
from app.services.keycloak_service import (
    build_logout_url,
    build_authorization_url,
    claims_from_token_response,
    code_challenge_s256,
    decode_token_claims,
    exchange_code_for_token,
    extract_roles,
    generate_code_verifier,
    now_ts,
    session_expiry_from_token,
    validate_token_claims,
)
from app.services.session_service import (
    SessionData,
    clear_session_cookie,
    create_login_state,
    create_session,
    can_access_login_after,
    delete_session,
    get_optional_session,
    get_session,
    has_admin_role,
    pop_login_state,
    set_session_cookie,
)

router = APIRouter(prefix="/auth", tags=["Auth"])

# Keycloak sends this when the browser comes back to an expired authentication
# session (e.g. after finishing an emailed verification link). A fresh login
# starts a new session, so restarting cannot loop.
_RESTARTABLE_ERROR_DESCRIPTIONS = {"authentication_expired"}
# Any other error (invalid_scope, unauthorized_client, ...) is returned again
# on every attempt, so restarting would bounce between Keycloak and here forever.
_LOGGED_OAUTH_ERRORS = {
    "access_denied",
    "invalid_request",
    "invalid_scope",
    "login_required",
    "server_error",
    "temporarily_unavailable",
    "unauthorized_client",
    "unsupported_response_type",
}


def _landing_route(session: SessionData) -> str:
    """Return the console route this session can actually use."""
    return (
        "admin_dashboard_page" if has_admin_role(session) else "owner_restaurants_page"
    )


@router.get("/login", name="login")
async def login(login_after: str | None = None) -> RedirectResponse:
    """Start the Keycloak Authorization Code + PKCE login flow."""
    nonce = secrets.token_urlsafe(24)
    code_verifier = generate_code_verifier()
    code_challenge = code_challenge_s256(code_verifier)
    state = create_login_state(
        nonce=nonce,
        code_verifier=code_verifier,
        login_after=login_after,
    )
    try:
        authorization_url = build_authorization_url(
            state=state,
            nonce=nonce,
            code_challenge=code_challenge,
        )
    except Exception as exc:
        logger.exception("auth_login: failed to build authorization URL")
        raise HTTPException(
            Config.HttpStatus.INTERNAL_SERVER_ERROR, "keycloak_discovery_failed"
        ) from exc
    logger.info("auth_login: redirecting to Keycloak authorization endpoint")
    return RedirectResponse(authorization_url, status_code=Config.HttpStatus.FOUND)


@router.get("/callback")
async def callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
) -> RedirectResponse:
    """Handle Keycloak callback, create a server-side session, and redirect home."""
    if error is not None:
        return _handle_oauth_error(request, error, error_description, state)
    if not code or not state:
        logger.info("auth_callback: missing code/state; restarting login flow")
        return RedirectResponse(
            str(request.url_for("login")),
            status_code=Config.HttpStatus.FOUND,
        )

    login_state = pop_login_state(state)
    if login_state is None:
        # Typical when the same email link is opened in a second tab: the first
        # tab already consumed (or replaced) the single-use state. The code is
        # never exchanged here; send the user somewhere harmless instead of a 400.
        session = get_optional_session(request)
        logger.info(
            "auth_callback: invalid/expired state; %s",
            "session exists, going to landing page"
            if session is not None
            else "restarting login flow",
        )
        route = "login" if session is None else _landing_route(session)
        return RedirectResponse(
            str(request.url_for(route)),
            status_code=Config.HttpStatus.FOUND,
        )

    try:
        token = exchange_code_for_token(
            code=code,
            code_verifier=login_state["code_verifier"],
        )
        claims = claims_from_token_response(token, expected_nonce=login_state["nonce"])
    except Exception as exc:
        logger.warning("auth_callback: token exchange or decoding failed")
        raise HTTPException(
            Config.HttpStatus.BAD_REQUEST, "token_exchange_failed"
        ) from exc

    user_id = claims.get("sub")
    if not isinstance(user_id, str) or not user_id:
        raise HTTPException(Config.HttpStatus.BAD_REQUEST, "missing_subject")

    role_claims = claims
    access_token = token.get("access_token")
    if isinstance(access_token, str):
        role_claims = validate_token_claims(decode_token_claims(access_token))

    expires_at = session_expiry_from_token(token)
    session_id, session_data = create_session(
        user_id=user_id,
        roles=extract_roles(role_claims),
        expires_at=expires_at,
        token_metadata={
            "expires_at": expires_at,
            "id_token": token.get("id_token"),
            "scope": token.get("scope"),
            "token_type": token.get("token_type"),
        },
    )
    # Land on the console the account can actually use; the landing page never
    # advertises the admin entry point.
    landing_route = _landing_route(session_data)
    login_after = login_state["login_after"]
    redirect_target = (
        login_after
        if can_access_login_after(session_data, login_after)
        else str(request.url_for(landing_route))
    )
    response = RedirectResponse(redirect_target, status_code=Config.HttpStatus.FOUND)
    set_session_cookie(response, session_id, max_age=max(1, expires_at - now_ts()))
    logger.info("auth_callback: session created for Keycloak subject")
    return response


def _handle_oauth_error(
    request: Request,
    error: str,
    error_description: str | None,
    state: str | None,
) -> RedirectResponse:
    """Restart only for an expired auth session; show an error page otherwise."""
    if state:
        _ = pop_login_state(state)
    # Only allow-listed values reach the log; the query string is user-controlled.
    logged_error = error if error in _LOGGED_OAUTH_ERRORS else "other"
    if (
        error == "temporarily_unavailable"
        and error_description in _RESTARTABLE_ERROR_DESCRIPTIONS
    ):
        logger.info("auth_callback: authentication expired; restarting login flow")
        return RedirectResponse(
            str(request.url_for("login")),
            status_code=Config.HttpStatus.FOUND,
        )
    logger.warning("auth_callback: Keycloak returned error=%s", logged_error)
    detail = "login_cancelled" if error == "access_denied" else "login_failed"
    raise HTTPException(Config.HttpStatus.BAD_REQUEST, detail)


@router.post("/logout")
async def logout(request: Request) -> RedirectResponse:
    """Delete the local session and redirect through Keycloak logout."""
    session_id = request.cookies.get(Config.SESSION_COOKIE_NAME)
    session = get_session(session_id) if session_id else None
    if session is not None:
        # Only meaningful while a session exists; without one, logout is a no-op
        # and rejecting it would just strand the user on an error page.
        form = await request.form()
        csrf_token = form.get("csrf_token")
        if not isinstance(csrf_token, str) or not secrets.compare_digest(
            csrf_token,
            session["csrf_token"],
        ):
            raise HTTPException(Config.HttpStatus.FORBIDDEN, "invalid_csrf_token")
    id_token_hint = session["token_metadata"].get("id_token") if session else None
    delete_session(session_id)
    try:
        logout_target = build_logout_url(
            id_token_hint=id_token_hint if isinstance(id_token_hint, str) else None
        )
    except Exception:
        logger.warning("auth_logout: failed to build Keycloak logout URL")
        logout_target = str(request.url_for("root"))
    response = RedirectResponse(logout_target, status_code=Config.HttpStatus.FOUND)
    clear_session_cookie(response)
    return response
