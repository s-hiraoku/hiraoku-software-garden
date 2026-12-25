"""Control plane and execution plumbing modules for Software Garden (Layer 2).

Everything in this package is replaceable orchestration/GitHub/worker/schedule
plumbing built on top of the reusable core modules (Layers 0-1). Core modules
must never import from ``garden.control``.
"""
