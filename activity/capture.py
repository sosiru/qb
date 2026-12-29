"""
Turning a request/response pair into storable, secret-free text.

Values whose key looks sensitive (passwords, OTPs, PINs, tokens, API keys, cookies…) are
replaced with MASK wherever they appear: query strings, headers, JSON and form bodies, and
JSON responses. Bodies are capped at ACTIVITY_LOG_MAX_BODY characters.
"""
import json

from django.conf import settings

MASK = "********"
SENSITIVE_PARTS = (
    "password", "passwd", "secret", "token", "otp", "api_key", "apikey", "authorization", "cookie",
    "cvv", "pass_key", "passkey", "private_key", "consumer_key", "client_key", "signature", "credential",
)
SENSITIVE_EXACT = {"pin", "code_hash", "key_hash", "token_hash", "csrfmiddlewaretoken"}
TEXT_TYPES = ("application/json", "text/", "application/xml", "application/x-www-form-urlencoded", "application/problem+json")


def max_body():
    return getattr(settings, "ACTIVITY_LOG_MAX_BODY", 64 * 1024)


def is_sensitive(key):
    k = str(key).lower().replace("-", "_")
    return k in SENSITIVE_EXACT or k.endswith("_pin") or k.startswith("pin_") or any(p in k for p in SENSITIVE_PARTS)


def mask(value):
    if isinstance(value, dict):
        return {k: (MASK if is_sensitive(k) and v not in (None, "") else mask(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [mask(v) for v in value]
    return value


def truncate(text):
    limit = max_body()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n… [truncated, {len(text) - limit} more characters]"


def querydict(qd):
    """QueryDict → plain dict; single values unwrapped, repeated keys kept as lists."""
    return mask({k: (v[0] if len(v) == 1 else v) for k, v in qd.lists()})


def headers(request):
    out = {}
    for key, value in request.headers.items():
        if key.lower() == "authorization" and value:
            scheme = value.split(" ", 1)[0] if " " in value else ""
            out[key] = f"{scheme} {MASK}".strip()
        elif is_sensitive(key):
            out[key] = MASK
        else:
            out[key] = value
    return out


def _decode(raw, content_type):
    """Bytes → masked text, or a short placeholder for binary payloads."""
    if not raw:
        return ""
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct and not ct.startswith(TEXT_TYPES) and not ct.endswith("+json"):
        return f"<{ct} · {len(raw):,} bytes>"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return f"<binary · {len(raw):,} bytes>"
    if ct.endswith("json") or text[:1] in "{[":
        try:
            return truncate(json.dumps(mask(json.loads(text)), ensure_ascii=False, default=str))
        except ValueError:
            pass
    if ct == "application/x-www-form-urlencoded":
        from django.http import QueryDict
        return truncate(json.dumps(querydict(QueryDict(text)), ensure_ascii=False))
    return truncate(text)


def read_request_body(request):
    """Read the body before the view consumes it. Multipart uploads are summarised after the view instead."""
    ct = request.content_type or ""
    if ct.startswith("multipart/"):
        return None
    try:
        return _decode(request.body, ct)
    except Exception as exc:  # RequestDataTooBig, client disconnects…
        return f"<unreadable body: {exc.__class__.__name__}>"


def multipart_body(request):
    try:
        files = {name: [{"name": f.name, "size": f.size, "content_type": f.content_type} for f in request.FILES.getlist(name)]
                 for name in request.FILES}
        return truncate(json.dumps({"fields": querydict(request.POST), "files": files}, ensure_ascii=False))
    except Exception as exc:
        return f"<unreadable multipart body: {exc.__class__.__name__}>"


def response_body(response):
    if getattr(response, "streaming", False):
        return "<streaming response>", None
    content = response.content or b""
    return _decode(content, response.get("Content-Type", "")), len(content)


def client_ip(request):
    """Real caller IP: CF-Connecting-IP (Cloudflare), else the first X-Forwarded-For hop, else the socket address."""
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    cloudflare = request.META.get("HTTP_CF_CONNECTING_IP", "").strip()
    if cloudflare and getattr(settings, "ACTIVITY_LOG_TRUST_FORWARDED", True):
        ip = cloudflare
    elif forwarded and getattr(settings, "ACTIVITY_LOG_TRUST_FORWARDED", True):
        ip = forwarded.split(",", 1)[0].strip()
    else:
        ip = request.META.get("HTTP_X_REAL_IP") or request.META.get("REMOTE_ADDR", "")
    return ip.removeprefix("::ffff:"), forwarded


def actor(request):
    """(id, label) of whoever made the request, whichever auth layer identified them."""
    for attr in ("api_user", "euser", "user"):
        user = request.__dict__.get(attr) if attr != "user" else getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", True) or getattr(user, "is_anonymous", False):
            continue
        label = ""
        for field in ("full_name", "get_full_name", "email", "phone_number", "username"):
            value = getattr(user, field, "")
            value = value() if callable(value) else value
            if value:
                label = str(value)
                break
        return str(getattr(user, "pk", "") or ""), (label or str(user))[:255]
    return "", ""
