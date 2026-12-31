"""mhero_auth — shared Casdoor (OIDC) login for m-hero web consoles.

Flask:   from mhero_auth.flask_adapter import init_app;  init_app(app, "hub")
FastAPI: from mhero_auth.asgi import AuthMiddleware;   app.add_middleware(AuthMiddleware, app_name="reportdb")
"""
from .core import (  # noqa: F401
    SSO_COOKIE_DEFAULT,
    AuthConfig,
    Authenticator,
    Decision,
    Request,
    Session,
    build_sso_cookie,
    clear_sso_cookie,
    is_allowed_return_url,
    mint_sso_ticket,
    sign_action_token,
    sign_sso_token,
    verify_action_token,
    verify_sso_ticket,
    verify_sso_token,
)
from .otp import (  # noqa: F401
    OtpError,
    OtpStore,
    generate_otp_code,
    hash_otp,
    normalize_cn_mobile,
    otp_store_path,
)
from .policy import (  # noqa: F401
    CANONICAL_REGIONS,
    DEFAULT_ROLE_TEMPLATES,
    TEMPLATE_APP_IDS,
    PolicyUnavailable,
    delete_account_binding,
    find_account_by_feishu_open_id,
    get_account_binding,
    get_role_template_apps,
    grant_readonly_apps,
    load_policy,
    lookup_contacts_supervisor_regions,
    normalize_region,
    normalize_regions,
    normalize_store_codes,
    policy_file_exists,
    policy_path,
    resolve_effective_apps,
    resolve_store_names,
    resolve_supervisor_regions,
    save_account_binding,
    save_role_template,
)
from .roles import (  # noqa: F401
    APP_ROLE_LABEL,
    LEVEL_ROLE_SUFFIX,
    RANK,
    ROLE_LABEL,
    ROLES,
)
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
