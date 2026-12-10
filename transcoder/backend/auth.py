"""The Self Serve login, checked on the server for every request under /transcoder/.

The Transcoder has no login of its own. It lives on the Self Serve portal's host, whose sign-in
leaves a cookie (`cnamet`, a JWT) in the browser for the whole site, so the same cookie
arrives with every Transcoder request. The portal answers
`POST /selfserve/v1/auth/isAuthenticated` with it: 200 and `"Status": "Pass"` for a valid
login, an error status otherwise. Like SMS for Rebuffer-Analyzer, it reads the token from the
`X-Access-Token` header as well as the cookie and expects `Menu: Login`, as its own pages send.
A visitor without a valid login is sent to the portal's home page to sign in.

nginx asks `GET /api/auth/verify` before serving the page, its assets or an API call
(`auth_request`), and a `before_request` hook applies the same check to anything reaching the
backend directly, so neither path is open. With `TRANSCODER_ENV=local` nothing is checked.

The portal is asked as rarely as the login allows:

- once per token per 4 hours (SELFSERVE_AUTH_MAX_CACHE_S), or until the token's own `exp`
  if sooner, so a signed-in user's clicks never reach the portal;
- requests that arrive together for an unknown token share one call;
- a token whose `exp` has passed is refused without a call;
- a refusal is kept for a minute, so a stale cookie cannot hammer the portal;
- a portal that cannot answer is never remembered, and never lets anyone in.

The cookie carries no `SameSite`, so a browser sends it with a form another site posts here:
a request that changes something must come from this deployment's own origin.

The token is a credential: it is never logged, never put in a URL or a message, and the cache
holds only its SHA-256.
"""
import base64
import hashlib
import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from config import get_settings

ALLOWED, REFUSED, UNVERIFIABLE = 200, 401, 503
# How the verify endpoint spells UNVERIFIABLE to nginx, whose auth_request takes only 2xx/401/403.
NGINX_UNVERIFIABLE = 403
USER_HEADER = "X-Transcoder-User"
LOGIN_HEADER = "X-Login-URL"

# Reachable without a login: the check itself, and the probes a load balancer or monitoring
# makes against the backend directly (they report state, never data).
EXEMPT_PATHS = ("/api/auth/verify", "/api/health", "/api/metrics", "/health")
CACHE_LIMIT = 10_000
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


@dataclass(frozen=True)
class Verdict:
    status: int
    user: str = ""
    reason: str = ""

    @property
    def allowed(self) -> bool:
        return self.status == ALLOWED


_cache: Dict[str, Tuple[Verdict, float]] = {}       # allowed verdicts
_refused: Dict[str, Tuple[Verdict, float]] = {}     # refusals, bounded on their own
# At most this many portal calls at once from this server; beyond that a request waits up to
# PORTAL_WAIT_S and is then answered "cannot verify" (503), never let in.
PORTAL_CONCURRENCY = 8
PORTAL_WAIT_S = 10.0
_portal_slots = threading.BoundedSemaphore(PORTAL_CONCURRENCY)
_cache_lock = threading.Lock()
_key_locks: Dict[str, threading.Lock] = {}
_logged: Dict[str, float] = {}


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
        _refused.clear()
        _key_locks.clear()


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def token_expiry(token: str) -> Optional[float]:
    """The token's `exp` from its JWT payload, read without verifying the signature: it only
    refuses early and bounds how long the portal's answer is trusted; it never lets anyone in."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload.encode()))
    except (ValueError, TypeError):
        return None
    exp = claims.get("exp") if isinstance(claims, dict) else None
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return None
    import math
    return float(exp) if math.isfinite(float(exp)) else None


def _cookies(cookie_header: Optional[str]) -> List[Tuple[str, str]]:
    """Every name=value pair in a Cookie header, in order, split by hand: SimpleCookie stops
    silently at the first cookie it finds malformed, losing every cookie after it."""
    pairs = []
    for part in (cookie_header or "").split(";"):
        name, sep, value = part.partition("=")
        if sep and name.strip():
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            pairs.append((name.strip(), value))
    return pairs


def cookie_token(cookie_header: Optional[str]) -> Optional[str]:
    wanted = get_settings().selfserve_cookie_name
    for name, value in _cookies(cookie_header):
        if name == wanted and value:
            return value
    return None


def _log_refusal(reason: str) -> None:
    """A refusal's reason, at most once a minute per reason. Never a token."""
    now = time.time()
    if now - _logged.get(reason, 0.0) >= 60:
        _logged[reason] = now
        logging.warning(f"Self Serve login refused: {reason}")


def _remember(key: str, verdict: Verdict, token: str) -> None:
    s = get_settings()
    now = time.time()
    if verdict.allowed:
        exp = token_expiry(token)
        lifetime = (exp - now) if exp is not None else float(s.selfserve_auth_fallback_s)
        # Portal tokens can be valid for a year or more: ask again at most every
        # SELFSERVE_AUTH_MAX_CACHE_S (4 h), so a disabled user is shut out within that time
        # while each signed-in user costs the portal one call per 4 hours at most.
        if s.selfserve_auth_max_cache_s > 0:
            lifetime = min(lifetime, float(s.selfserve_auth_max_cache_s))
    elif verdict.status == REFUSED:
        lifetime = float(s.selfserve_auth_refused_cache_s)
    else:
        return                       # the portal could not answer: ask again next time
    if lifetime <= 0:
        return
    # Refusals live in their own store: a flood of junk tokens can only push out other
    # refusals, never a signed-in user's entry.
    store = _cache if verdict.allowed else _refused
    with _cache_lock:
        if len(store) >= CACHE_LIMIT:
            for stale in [k for k, (_, until) in store.items() if until <= now]:
                del store[stale]
            if len(store) >= CACHE_LIMIT:
                store.pop(next(iter(store)))
        store[key] = (verdict, now + lifetime)


def _read_user(body: str) -> Tuple[bool, str]:
    try:
        payload = json.loads(body)
    except ValueError:
        return False, ""
    if not isinstance(payload, dict) or str(payload.get("Status", "")).lower() != "pass":
        return False, ""
    data = payload.get("UserData")
    if isinstance(data, dict):
        return True, str(data.get("knoxId") or data.get("userId") or "")
    return True, ""


def _ask_portal(token: str) -> Verdict:
    import requests
    s = get_settings()
    url = f"{s.selfserve_origin}{s.selfserve_verify_path}"
    try:
        r = requests.post(url, data=b"", timeout=s.selfserve_timeout_s, allow_redirects=False,
                          headers={
                              "Cookie": f"{s.selfserve_cookie_name}={token}",
                              s.selfserve_token_header: token,
                              "Menu": s.selfserve_menu,
                              "Origin": s.selfserve_origin,
                              "Referer": f"{s.selfserve_origin}/",
                              "Accept": "application/json",
                              "User-Agent": "Transcoder",
                          })
    except requests.RequestException as e:
        logging.warning(f"The Self Serve login check did not answer: {type(e).__name__}")
        return Verdict(UNVERIFIABLE, reason="The Self Serve login service did not answer.")
    if 300 <= r.status_code < 400:
        _log_refusal(f"the portal redirected (HTTP {r.status_code}) to "
                     f"{urlsplit(r.headers.get('Location', '')).path or '?'}")
        return Verdict(REFUSED, reason="The Self Serve login is not valid.")
    if r.status_code == 200:
        passed, user = _read_user(r.text)
        if passed:
            return Verdict(ALLOWED, user=user)
        _log_refusal("the portal answered 200 without Status=Pass")
        return Verdict(REFUSED, reason="The Self Serve login is not valid.")
    if r.status_code in (502, 503, 504):     # the portal (or its gateway) is down
        logging.warning(f"The Self Serve login check answered HTTP {r.status_code}")
        return Verdict(UNVERIFIABLE, reason=f"The Self Serve login service answered HTTP "
                                            f"{r.status_code}.")
    # Any other status: the portal did not accept the token.
    _log_refusal(f"the portal answered HTTP {r.status_code}")
    return Verdict(REFUSED, reason="The Self Serve login is not valid.")


def verify(token: Optional[str]) -> Verdict:
    """Whether this visitor may use the Transcoder."""
    s = get_settings()
    if not s.login_required:
        return Verdict(ALLOWED, user="local")
    if not token:
        _log_refusal(f"no {s.selfserve_cookie_name} cookie in the request")
        return Verdict(REFUSED, reason="No Self Serve login was presented.")
    if len(token) > 4096 or token.count(".") != 2:
        # Not a JWT at all: refused without asking the portal, so junk cookies cost it nothing.
        _log_refusal("the cookie is not a JWT")
        return Verdict(REFUSED, reason="The Self Serve login is not valid.")
    exp = token_expiry(token)
    if exp is not None and exp <= time.time():
        _log_refusal("the token's exp has passed")
        return Verdict(REFUSED, reason="The Self Serve login has expired.")

    key = _digest(token)
    with _cache_lock:
        cached = _cache.get(key) or _refused.get(key)
        if cached is not None and cached[1] > time.time():
            return cached[0]
        lock = _key_locks.setdefault(key, threading.Lock())
    # Requests that arrive together for the same new token share one call to the portal.
    with lock:
        with _cache_lock:
            cached = _cache.get(key) or _refused.get(key)
            if cached is not None and cached[1] > time.time():
                return cached[0]
        if not _portal_slots.acquire(timeout=PORTAL_WAIT_S):
            logging.warning("Self Serve login checks are saturated; answering 'cannot verify'")
            with _cache_lock:
                _key_locks.pop(key, None)
            return Verdict(UNVERIFIABLE, reason="The login service is busy. Try again shortly.")
        try:
            verdict = _ask_portal(token)
        except Exception as e:
            logging.warning(f"The Self Serve login check failed: {type(e).__name__}")
            verdict = Verdict(UNVERIFIABLE, reason="The Self Serve login could not be checked.")
        finally:
            _portal_slots.release()
        _remember(key, verdict, token)
    with _cache_lock:
        _key_locks.pop(key, None)
    return verdict


def refusal_body(verdict: Verdict) -> dict:
    return {"detail": verdict.reason or "Sign in to Self Serve to use the Transcoder.",
            "login_url": get_settings().login_url}


def _allowed_origins() -> set:
    s = get_settings()
    out = {o.rstrip("/") for o in s.cors_origins}
    out.add(s.public_origin.rstrip("/"))
    return out


def cross_site(method: str, origin: Optional[str], referer: Optional[str]) -> bool:
    """Whether a request that changes something came from another site. A request naming
    neither Origin nor Referer is not a browser's and is left to the cookie check."""
    if method.upper() in SAFE_METHODS:
        return False
    if origin:
        src = origin
    elif referer:
        parts = urlsplit(referer)
        src = f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else "null"
    else:
        return False
    return src == "null" or src.rstrip("/") not in _allowed_origins()


def exempt(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in EXEMPT_PATHS)


def install(app) -> None:
    """The login check for /api/* on the Flask app, plus GET /api/auth/verify for nginx."""
    from flask import g, jsonify, request

    @app.route("/api/auth/verify", methods=["GET"])
    def auth_verify():
        verdict = verify(cookie_token(request.headers.get("Cookie")))
        if not verdict.allowed:
            status = NGINX_UNVERIFIABLE if verdict.status == UNVERIFIABLE else REFUSED
            resp = jsonify(refusal_body(verdict))
            resp.status_code = status
            resp.headers[LOGIN_HEADER] = get_settings().login_url
            resp.headers["Cache-Control"] = "no-store"
            return resp
        resp = app.response_class(status=200)
        resp.headers[USER_HEADER] = verdict.user
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.before_request
    def require_login():
        s = get_settings()
        if not s.login_required:
            return None
        path = request.path
        if not path.startswith("/api") or exempt(path):
            return None
        if cross_site(request.method, request.headers.get("Origin"), request.headers.get("Referer")):
            resp = jsonify({"detail": "Refused: the request did not come from a Transcoder page."})
            resp.status_code = 403
            return resp
        verdict = verify(cookie_token(request.headers.get("Cookie")))
        if verdict.allowed:
            g.user = verdict.user
            return None
        resp = jsonify(refusal_body(verdict))
        resp.status_code = verdict.status
        resp.headers[LOGIN_HEADER] = s.login_url
        resp.headers["Cache-Control"] = "no-store"
        return resp
