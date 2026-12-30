"""mhero_auth — shared Casdoor (OIDC) login for m-hero web consoles.

Flask:   from mhero_auth.flask_adapter import init_app;  init_app(app, "hub")
FastAPI: from mhero_auth.asgi import AuthMiddleware;   app.add_middleware(AuthMiddleware, app_name="reportdb")
"""
from .core import AuthConfig, Authenticator, Decision, Request, Session  # noqa: F401
from .privacy import (  # noqa: F401
    mask_id_card,
    mask_phone,
    mask_sensitive_obj,
    mask_sensitive_text,
)
from .store_groups import (  # noqa: F401
    DEFAULT_GROUPS_DB_PATH,
    STORE_SYSTEM_ROUTES,
    build_store_cross_links,
    lookup_store_detail,
    lookup_vehicles_owners,
    owner_profile_url,
    segments_public_base,
    store_profile_url,
    vehicle_profile_url,
)

__version__ = "0.1.0"
