"""Application services for the DDA call center (plan tasks 5+).

Services orchestrate the persistence repositories, the security primitives and the external
gateway protocols; HTTP route modules and workflow modules call them. Each service takes its
collaborators explicitly, so tests inject the Task 4 mocks and a test-local session.
"""
