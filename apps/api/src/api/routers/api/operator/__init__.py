"""The operator console route group, mounted at ``/api/operator``.

The group declares its access rule empty, explicitly: ``session.py`` serves sign-in and
sign-out, which authenticate the caller themselves (a same-origin ``Origin`` on sign-in, the
session cookie plus the CSRF header on sign-out), so no router-level dependency is imposed
here. The ``secured`` child package layers ``require_operator`` on top for the console's data
routes. The declaration is what keeps the subtree fail-closed: a route module cannot land in
this tree without an explicit access decision in one of these ``__init__`` files.
"""

from fastapi import params

segment = "operator"

dependencies: tuple[params.Depends, ...] = ()
