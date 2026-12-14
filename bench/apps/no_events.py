"""Build the benchmark from the installed dispatch, without lifecycle guards."""
import ast
import dis
import inspect
from textwrap import dedent
from types import CodeType, FunctionType

from blackbull import BlackBull


class _StripEvents(ast.NodeTransformer):
    def visit_Assign(self, node):
        if ast.unparse(node) == 'dispatcher = self._dispatcher':
            return None
        return self.generic_visit(node)

    def visit_Call(self, node):
        if (isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == 'dispatcher'
                and node.func.attr in ('has_listeners', 'has_any_listeners')):
            return ast.copy_location(ast.Constant(False), node)
        return self.generic_visit(node)


def _without_events(method):
    method = inspect.unwrap(method)
    tree = _StripEvents().visit(ast.parse(dedent(inspect.getsource(method))))
    code = compile(tree, inspect.getfile(method), 'exec')
    body, = (c for c in code.co_consts if isinstance(c, CodeType) and c.co_name == method.__name__)
    if any(op.argval == 'dispatcher' for op in dis.get_instructions(body)):
        raise RuntimeError(f'Unrecognized event dispatch in {method.__name__}')
    return FunctionType(body, method.__globals__, method.__name__, method.__defaults__)


class NoEventsBlackBull(BlackBull):
    _dispatch = _without_events(BlackBull._dispatch)
    _handle = _without_events(BlackBull._handle)
    __call__ = _without_events(BlackBull.__call__)
