"""
PrivateNetworkMiddleware — keep a deployment (stage by default) reachable from private networks only.

Enabled by PRIVATE_NETWORK_ONLY (default on when ENV=stage). A request is let through when its client IP
falls in PRIVATE_NETWORK_CIDRS, or its path is a health check (so the cluster can probe it). Everything
else gets a plain-text 403.

Client IP: the public hosts are proxied by Cloudflare, so with TRUST_PROXY_HEADERS on (default in
stage/production) we read CF-Connecting-IP, then the first hop of X-Forwarded-For, then REMOTE_ADDR.
With it off only REMOTE_ADDR counts. Trusting the headers is only safe while the origin is reachable
through Cloudflare / the ingress alone.

This is defence in depth. The primary control for stage-* hosts should be Cloudflare Access (or an
ingress IP allow-list), which stops traffic before it reaches the cluster.

It sits first in MIDDLEWARE, before the activity log: refused requests never touch the database, so
scanners hitting stage cannot fill the activity log or cost a DB write each; the edge/ingress logs
still record them.

The same file (modulo indentation) lives in mvpm/mvpm/private_network.py — keep them in step.
"""
import functools
import ipaddress
import logging

from django.conf import settings
from django.http import HttpResponseForbidden

from .environment import DEFAULT_PRIVATE_NETWORK_CIDRS, HEALTH_CHECK_PATHS, STAGE

logger = logging.getLogger(__name__)

STAGE_MESSAGE = "This staging environment is only available on the private network."
GENERIC_MESSAGE = "This service is only available on the private network."


@functools.lru_cache(maxsize=8)
def _networks(cidrs):
    return tuple(ipaddress.ip_network(cidr, strict=False) for cidr in cidrs)


def client_ip(meta, trust_proxy_headers):
    """Best guess at the caller's IP from a request.META mapping."""
    if trust_proxy_headers:
        cloudflare = (meta.get("HTTP_CF_CONNECTING_IP") or "").strip()
        if cloudflare:
            return cloudflare
        forwarded = (meta.get("HTTP_X_FORWARDED_FOR") or "").split(",", 1)[0].strip()
        if forwarded:
            return forwarded
    return (meta.get("REMOTE_ADDR") or "").strip()


def request_ip(meta):
    """Caller IP for audit/activity records behind Cloudflare: CF-Connecting-IP (set by Cloudflare, the real client),
    then the first X-Forwarded-For hop, then X-Real-IP, then the socket address."""
    ip = (meta.get("HTTP_CF_CONNECTING_IP") or "").strip()
    if not ip:
        ip = (meta.get("HTTP_X_FORWARDED_FOR") or "").split(",", 1)[0].strip()
    if not ip:
        ip = (meta.get("HTTP_X_REAL_IP") or meta.get("REMOTE_ADDR") or "").strip()
    return ip.removeprefix("::ffff:")


def ip_allowed(ip, cidrs):
    text = (ip or "").strip().strip("[]")
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return any(address.version == network.version and address in network for network in _networks(tuple(cidrs)))


def is_exempt(path, exempt_paths=HEALTH_CHECK_PATHS):
    normalized = "/" + (path or "").strip("/")
    return normalized in {"/" + p.strip("/") for p in exempt_paths}


class PrivateNetworkMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not getattr(settings, "PRIVATE_NETWORK_ONLY", False):
            return self.get_response(request)
        if is_exempt(request.path_info, getattr(settings, "PRIVATE_NETWORK_EXEMPT_PATHS", HEALTH_CHECK_PATHS)):
            return self.get_response(request)
        ip = client_ip(request.META, getattr(settings, "TRUST_PROXY_HEADERS", False))
        if ip_allowed(ip, getattr(settings, "PRIVATE_NETWORK_CIDRS", DEFAULT_PRIVATE_NETWORK_CIDRS)):
            return self.get_response(request)
        logger.info("private_network.blocked ip=%s method=%s path=%s", ip or "-", request.method, request.path)
        message = STAGE_MESSAGE if getattr(settings, "ENV", "") == STAGE else GENERIC_MESSAGE
        return HttpResponseForbidden(message, content_type="text/plain; charset=utf-8")
