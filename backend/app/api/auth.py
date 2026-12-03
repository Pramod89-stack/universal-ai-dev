from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from .. import auth
from ..config import IS_PRODUCTION

router = APIRouter(prefix="/api/auth", tags=["authentication"])

class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=300)


def _address_key(request):
    # Do not trust forwarded headers unless a separately configured proxy trust layer exists.
    import hashlib
    address = request.client.host if request.client else "unknown"
    return hashlib.sha256(address.encode()).hexdigest()


def _set_session(response, issued):
    token, csrf, expires = issued
    response.set_cookie(auth.COOKIE_NAME, token, httponly=True, secure=IS_PRODUCTION,
        samesite="lax", max_age=auth.SESSION_HOURS * 3600, path="/")
    return {"csrf_token": csrf, "expires_at": expires.isoformat()}


def _bad_auth(exc):
    if isinstance(exc, auth.AuthRateLimited):
        raise HTTPException(429, "Too many authentication attempts. Try again later.", headers={"Retry-After": str(auth.RATE_WINDOW_SECONDS)})
    if isinstance(exc, auth.AuthInputError):
        raise HTTPException(400, str(exc))
    raise HTTPException(401, "Username or password is incorrect.")


@router.post("/login")
def login(body: Credentials, request: Request, response: Response):
    auth.revoke(request.cookies.get(auth.COOKIE_NAME))
    try:
        user_id, username, issued = auth.login(body.username, body.password, _address_key(request))
    except (auth.AuthInvalid, auth.AuthRateLimited, auth.AuthInputError) as exc:
        _bad_auth(exc)
    return {"user": {"id": user_id, "username": username}, **_set_session(response, issued)}


@router.get("/me")
def me(request: Request):
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(401, "Authentication required.")
    return {"user": {"id": user["id"], "username": user["username"]}, "csrf_token": request.state.csrf_token, "expires_at": user["expires_at"]}


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response):
    auth.revoke(request.cookies.get(auth.COOKIE_NAME))
    response.delete_cookie(auth.COOKIE_NAME, path="/", httponly=True, secure=IS_PRODUCTION, samesite="lax")


@router.get("/config")
def auth_config():
    return {"hosted_auth": IS_PRODUCTION}
