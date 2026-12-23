"""External gateway contracts for the DDA call center.

Later tasks implement these protocols with real HTTP transports (Genesys, UAEPASS, ServiceNow,
email/SMS providers, and the Mistral session API). This task defines only the contracts and the
configurable in-memory mocks; no transport implementation lives here.
"""
