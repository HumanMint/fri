"""Build the controller's app quickly in tests: FastAPI analyses each endpoint's signature once per process.

Nearly every test builds its own app, and FastAPI spent most of that time working out the same 129 signatures
again. The app, its routes, endpoints and store are still new each time; only the finished analysis is reused, and
only for the same function with the same annotations and defaults.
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


def get_dependant(*, call, **options):
    if type(call) is not FunctionType:
        return analyse(call=call, **options)
    key = (call.__module__, call.__qualname__, call.__code__, repr(call.__defaults__), repr(call.__kwdefaults__),
           tuple(call.__annotations__.items()), repr(sorted(options.items())))
    try:
        found = analysed.get(key)
    except TypeError:  # An annotation that can't be hashed.
        return analyse(call=call, **options)
    if found is None:
        found = analyse(call=call, **options)
        if found.dependencies:  # Those hold functions of this app.
            return found
        analysed[key] = fresh(found, None)
    return fresh(found, call)


def install():
    fastapi.dependencies.utils.get_dependant = fastapi.routing.get_dependant = get_dependant
