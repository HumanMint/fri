"""Build the controller's app quickly in tests: FastAPI analyses each endpoint's signature once per process.

Nearly every test builds its own app, and FastAPI spent most of that time working out the same 129 signatures
again. The app, its routes, endpoints and store are still new each time; only the finished analysis is reused, and
only for the same function with the same annotations and no defaults.
"""

import dataclasses
from types import FunctionType

import fastapi.dependencies.utils
import fastapi.routing

analyse = fastapi.dependencies.utils.get_dependant
analysed = {}


def fresh(dependant, call):
    """A copy with its own lists, as callers add to them."""
    lists = {field.name: list(value) for field in dataclasses.fields(dependant)
             if isinstance(value := getattr(dependant, field.name), list)}
    return dataclasses.replace(dependant, **lists, call=call)


def identity(call, options):
    """Everything the analysis reads, or None for a function to analyse each time: a default such as Header(alias=...)
    can't be told from another by its repr."""
    if type(call) is not FunctionType or call.__defaults__ or call.__kwdefaults__ or hasattr(call, '__wrapped__'):
        return None
    annotations = call.__annotations__.items()
    if any(isinstance(kind, str) and not kind.isidentifier() for _, kind in annotations):
        return None
    # A name in quotes stands for what the module calls by it now, which a test may have replaced.
    return (call.__module__, call.__qualname__, call.__code__, tuple(sorted(options.items())), tuple(
        (name, call.__globals__.get(kind, kind) if isinstance(kind, str) else kind) for name, kind in annotations))


def get_dependant(*, call, **options):
    key = identity(call, options)
    try:
        found = analysed.get(key)
    except TypeError:  # An annotation or option that can't be hashed.
        key = found = None
    if found is None:
        found = analyse(call=call, **options)
        if key is None or found.dependencies:  # Those hold functions of this app.
            return found
        analysed[key] = fresh(found, None)
    return fresh(found, call)


def install():
    fastapi.dependencies.utils.get_dependant = fastapi.routing.get_dependant = get_dependant
