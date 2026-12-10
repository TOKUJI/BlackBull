"""Without fork (Windows), several workers or reload are refused at startup (BLA-691).

The refusal comes before warm-up and before any socket is bound, so it is the
one message the user sees.
"""
import multiprocessing

import pytest

from blackbull import BlackBull
from blackbull.app import serve


@pytest.fixture
def no_fork(monkeypatch):
    """The start methods as Windows reports them."""
    real = multiprocessing.get_context

    def get_context(method=None):
        if method == 'fork':
            raise ValueError("cannot find context for 'fork'")
        return real(method)

    monkeypatch.setattr(multiprocessing, 'get_all_start_methods', lambda: ['spawn'])
    monkeypatch.setattr(multiprocessing, 'get_context', get_context)


@pytest.mark.parametrize('options', [
    {'workers': 2},
    {'workers': 0},
    {'workers': 1, 'reload': True},
], ids=['two-workers', 'cpu-count', 'reload'])
def test_refused_before_warmup_and_bind(no_fork, options):
    app = BlackBull()
    warmed = []

    @app.on_warmup
    async def warm(app):
        warmed.append(True)

    with pytest.raises(RuntimeError, match='fork') as caught:
        serve(app, port=0, **options)
    assert 'workers=1' in str(caught.value)
    assert warmed == []
