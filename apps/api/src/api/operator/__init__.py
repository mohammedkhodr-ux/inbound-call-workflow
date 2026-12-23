"""Operator console support: session dependencies and API schemas (plan task 3).

The route modules live under ``api.routers.api.operator``; this package holds what they and
the secured route group share — the ``require_operator`` / ``require_operator_csrf``
dependencies and the sign-in schemas — so the access rule the router tree declares has one
obvious home.
"""
