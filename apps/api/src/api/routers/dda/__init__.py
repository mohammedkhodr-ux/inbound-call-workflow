"""The DDA call-center route group, mounted at the URL tree's root.

``segment = ""`` keeps the spec's exact boundary paths — `/health`, `/webhooks/genesys`,
`/webhooks/mistral`, `/auth/uaepass/callback`, `/survey/{token}` — instead of prefixing them with
the group's name. The access rule is declared empty: each route verifies its own credential in
the handler (webhook HMAC, OIDC state, call session, survey token), as the spec's boundary
contracts describe, so no router-level dependency is imposed here.

The group also declares the route modules it serves (``ROUTE_MODULES``) and imports them, so the
served surface is registered explicitly in one place. The scaffold file router mounts each
module's module-level ``router`` at the URL its file path names; importing the modules here
registers them with the group and makes an import failure in any of them fail app assembly
loudly instead of silently shrinking the URL tree. Registration never re-mounts a router:
mounting stays the file router's job.
"""

from fastapi import params

from . import auth, health, survey, webhooks  # noqa: F401
from .call_api import route as _call_api_route  # noqa: F401

segment = ""

dependencies: tuple[params.Depends, ...] = ()

ROUTE_MODULES: tuple[str, ...] = ("health", "auth", "webhooks", "survey", "call_api.route")
