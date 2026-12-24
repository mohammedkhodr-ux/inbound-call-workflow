"""The authenticated operator routes, hanging directly off ``/api/operator``.

``segment = ""`` keeps child route modules at the group's own path, and the access rule
cascades ``require_operator`` to every module placed here: a secured child inherits the
session, expiry, revocation, and role checks by construction. Mutating children add
``require_operator_csrf`` in the module itself. A route that needs no session does not belong
in this package.
"""

from fastapi import Depends, params

from api.operator.dependencies import require_operator

segment = ""

dependencies: tuple[params.Depends, ...] = (Depends(require_operator),)
