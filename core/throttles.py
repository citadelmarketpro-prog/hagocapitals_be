from rest_framework.throttling import ScopedRateThrottle, SimpleRateThrottle


class RegisterRateThrottle(ScopedRateThrottle):
    """Per-IP limit on account creation — see DEFAULT_THROTTLE_RATES["register"]
    in settings. Keeps a scripted signup bot from creating dozens of accounts
    even if it rotates through disposable email domains."""
    scope = "register"


class ContactRateThrottle(SimpleRateThrottle):
    """Per-visitor limit on the public contact form — see
    DEFAULT_THROTTLE_RATES["contact"]. Keys on X-Real-IP, which nginx sets
    from the real connection address (overwriting anything the client sends);
    without it every request proxied through the Next.js server would share
    one IP and the limit would apply to all visitors at once."""
    scope = "contact"

    def get_cache_key(self, request, view):
        ident = request.META.get("HTTP_X_REAL_IP") or self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}

