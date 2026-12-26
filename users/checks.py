from django.conf import settings
from django.core.checks import Warning, register


@register()
def client_ip_header_needs_trusted_proxies(app_configs, **kwargs):
    """CLIENT_IP_HEADER is ignored unless the request comes from one of
    TRUSTED_PROXY_IPS (users.security.get_client_ip). With the header set and
    no proxies listed, every client behind the proxy shares the proxy's
    address, and so a single per-source login limit (users.throttle)."""
    if getattr(settings, "CLIENT_IP_HEADER", "") and not getattr(settings, "TRUSTED_PROXY_IPS", None):
        return [
            Warning(
                "CLIENT_IP_HEADER is set but TRUSTED_PROXY_IPS is empty, so the header is ignored.",
                hint=(
                    "List the reverse proxy in TRUSTED_PROXY_IPS (an address, CIDR range or "
                    "host name such as 'nginx'), or unset CLIENT_IP_HEADER."
                ),
                id="users.W001",
            )
        ]
    return []
