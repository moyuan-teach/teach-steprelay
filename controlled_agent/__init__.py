"""Compatibility imports for existing StepRelay clients."""
import sys

from steprelay import Actor, Engine, Fault, Field, Invocation, Registry, Rejected, Retryable, Tool
from steprelay import __all__, __version__, api, engine, plans, projection, storage, tools

# Keep class and exception identity across imports from either package.
for _module in (api, engine, plans, projection, storage, tools):
    sys.modules[f"{__name__}.{_module.__name__.split('.')[-1]}"] = _module
