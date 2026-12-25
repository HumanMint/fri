"""The tests' quicker app (app_memo.py) must be the app FastAPI would have built."""
import dataclasses

import app_memo
import pytest
from fastapi import Body, Header, Query
from fastapi.routing import APIRoute
from pydantic import BaseModel

from fri.state.api import create_app
from fri.state.config import Settings

LISTS = ('path_params', 'query_params', 'header_params', 'cookie_params', 'body_params', 'dependencies')


def field(item):
    """A parameter in full: the repr of its field_info leaves out the alias and the limits."""
    info = item.field_info
    return (type(info), item.name, item.mode, item.config, info.annotation, info.alias, info.validation_alias, info.default,
            info.default_factory, repr(info.metadata), getattr(info, 'embed', None), getattr(info, 'convert_underscores', None))


def described(dependant):
    """Everything FastAPI worked out about an endpoint, with functions by name."""
    return {part.name: [described(item) if part.name == 'dependencies' else field(item) for item in value]
            if isinstance(value := getattr(dependant, part.name), list)
            else getattr(value, '__qualname__', value) for part in dataclasses.fields(dependant)}


def routes(path):
    app = create_app(Settings(path, '123', '10', 'r'*32, 'w'*32, 'd'*32, fri_token='f'*32))
    return [route for route in app.routes if isinstance(route, APIRoute)]


def test_a_memoised_app_has_the_routes_fastapi_builds(tmp_path, monkeypatch):
    monkeypatch.setattr(app_memo, 'analysed', {})
    first = routes(tmp_path/'first.db')
    analysed = dict(app_memo.analysed)
    memoised = routes(tmp_path/'memoised.db')
    assert len(analysed) > 100 and app_memo.analysed == analysed  # The second app needed no analysis of its own.
    monkeypatch.setattr('fastapi.routing.get_dependant', app_memo.analyse)
    monkeypatch.setattr('fastapi.dependencies.utils.get_dependant', app_memo.analyse)
    built = routes(tmp_path/'built.db')
    assert [described(route.dependant) for route in memoised] == [described(route.dependant) for route in built]
    # Each app calls its own functions, never those of the app the analysis came from.
    assert all(route.dependant.call is route.endpoint and
               [item.call for item in route.dependant.dependencies] == [item.dependency for item in route.dependencies]
               for route in memoised)
    # Nor does it share anything that another app could add to.
    parts = {part.name for part in dataclasses.fields(built[0].dependant)}
    assert parts == {*LISTS, *(name for name in parts if all(
        isinstance(getattr(route.dependant, name), (str, bool, type(None))) or name == 'call' for route in memoised))}
    held = [{id(getattr(d, name)) for d in dependants for name in LISTS} for dependants in (
        [route.dependant for route in first], [route.dependant for route in memoised], app_memo.analysed.values())]
    assert not held[0] & held[1] and not (held[0] | held[1]) & held[2]


class Old(BaseModel):
    text: str


class New(BaseModel):
    number: int


Model = Old


def endpoint(default):
    def answer(value: str = default):
        return value
    return answer


@pytest.mark.parametrize('one,other', [
    (Header(None, alias='x-a'), Header(None, alias='x-b')), (Query('', max_length=1), Query('', max_length=2)),
    (Body('', embed=True), Body('', embed=False))], ids=['alias', 'limit', 'embed'])
def test_functions_that_look_alike_keep_their_own_analysis(one, other):
    for default in (one, other):
        found, built = (analyse(call=endpoint(default), path='/') for analyse in (app_memo.get_dependant, app_memo.analyse))
        assert described(found) == described(built)


def test_a_replaced_request_model_is_analysed_again(monkeypatch):
    def answer(body: 'Model'):
        return body
    for model in (Old, New):
        monkeypatch.setitem(globals(), 'Model', model)
        found = app_memo.get_dependant(call=answer, path='/')
        assert [item.field_info.annotation for item in found.body_params + found.query_params] == [model]
