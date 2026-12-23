"""The DDA Call API route group, mounted at ``/call-api``.

The group deliberately declares no shared credential dependency: ``get_call_context`` uses its
single-use token, and every later route verifies its own bearer call session in the backend service.
"""

from fastapi import params

segment = "call-api"
dependencies: tuple[params.Depends, ...] = ()
