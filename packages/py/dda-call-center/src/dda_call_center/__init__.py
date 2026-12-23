"""The DDA call-center domain package, shared by the API app and the workflow worker.

Later plan tasks add the persistence wiring, security primitives, adapter contracts, services,
voice configuration and templates here; HTTP route modules live in the API app's router tree
(`apps/api/src/api/routers/dda/`) and workflow modules in `apps/worker/src/worker/workflows/`, per
the scaffold's conventions.
"""
