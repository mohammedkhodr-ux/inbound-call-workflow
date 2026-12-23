"""The DDA call-center route group, mounted at the URL tree's root.

``segment = ""`` keeps the spec's exact boundary paths — `/health`, `/webhooks/genesys`,
`/webhooks/mistral`, `/auth/uaepass/callback`, `/survey/{token}` — instead of prefixing them with
the group's name. The access rule is declared empty: each route verifies its own credential in
the handler (webhook HMAC, OIDC state, call session, survey token), as the spec's boundary
contracts describe, so no router-level dependency is imposed here.

Route modules register through the scaffold's actual mechanism: the file router discovers each
module's module-level ``router`` and mounts it at the URL its file path names, so
``survey.py``'s router serves `/survey/{token}`. This package declares only the URL segment and
the access rule; it holds no registration metadata of its own.
"""

from fastapi import params

segment = ""

dependencies: tuple[params.Depends, ...] = ()
