"""The tests' quicker app (app_memo.py) must be the app FastAPI would have built."""
import dataclasses

import app_memo
from fastapi.routing import APIRoute

from fri.state.api import create_app
from fri.state.config import Settings


def described(dependant):
    """Everything FastAPI worked out about an endpoint, with functions by name."""
    return {field.name: [described(item) if field.name == 'dependencies' else repr(item) for item in value]
            if isinstance(value := getattr(dependant, field.name), list)
            else getattr(value, '__qualname__', value) for field in dataclasses.fields(dependant)}


def routes(path):
    app = create_app(Settings(path, '123', '10', 'r'*32, 'w'*32, 'd'*32, fri_token='f'*32))
    return [route for route in app.routes if isinstance(route, APIRoute)]


def test_a_memoised_app_has_the_routes_fastapi_builds(tmp_path, monkeypatch):
    routes(tmp_path/'first.db')
    memoised = routes(tmp_path/'memoised.db')
    monkeypatch.setattr('fastapi.routing.get_dependant', app_memo.analyse)
    monkeypatch.setattr('fastapi.dependencies.utils.get_dependant', app_memo.analyse)
    built = routes(tmp_path/'built.db')
    assert len(built) > 100
    assert [described(route.dependant) for route in memoised] == [described(route.dependant) for route in built]
    # Each app calls its own functions, never those of the app the analysis came from.
    assert all(route.dependant.call is route.endpoint and
               [item.call for item in route.dependant.dependencies] == [item.dependency for item in route.dependencies]
               for route in memoised)
