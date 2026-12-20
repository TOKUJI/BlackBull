"""Dataclass binding for JSON bodies and HTML forms, and the query-parameter coercers."""
import dataclasses
import math
import operator
import re
import sys
import types
import typing
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from functools import partial
from http import HTTPStatus
from typing import Annotated, Any, Union, get_args, get_origin

from .env import get_settings
from .errors import HTTPException
from .multipart import UploadFile


class ValidationError(HTTPException):
    """Input that broke a field's type or rule, answered ``422 {"errors": {...}}``.

    ``errors`` maps a dotted field path (``""`` for the whole input) to a
    message.  ``values`` is the input as received, to re-render a form.  Raise
    it from ``__post_init__`` for rules that span fields.
    """

    def __init__(self, errors: Mapping[str, str], values: Mapping[str, Any] | None = None):
        super().__init__(HTTPStatus.UNPROCESSABLE_ENTITY,
                         '; '.join(f'{k}: {m}' if k else m for k, m in errors.items()))
        self.errors = dict(errors)
        self.values = dict(values or {})


_QUERY_BOOL_STRINGS: dict[str, bool] = {
    '1': True, 'true': True, 'yes': True, 'on': True,
    '0': False, 'false': False, 'no': False, 'off': False,
}


def _coerce_query_bool(raw: str) -> bool:
    try:
        return _QUERY_BOOL_STRINGS[raw.lower()]
    except KeyError:
        raise ValueError(f'not a boolean: {raw!r}') from None


def _identity_str(raw: str) -> str:
    return raw


# What OpenAPI's integer and number mean in text: ASCII digits, no sign but
# '-', no '_' or spaces, and a finite float.
_FLOAT_TEXT = re.compile(r'-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')


def _parse_int(raw: str) -> int:
    if raw.isascii() and (raw.isdigit() or raw[:1] == '-' and raw[1:].isdigit()):
        return int(raw)
    raise ValueError(f'not an integer: {raw!r}')


def _parse_float(raw: str) -> float:
    value = float(raw) if _FLOAT_TEXT.fullmatch(raw) else math.inf
    if not math.isfinite(value):
        raise ValueError(f'not a finite number: {raw!r}')
    return value


# Scalar annotation → coercer for query params and form fields.  ``bool`` is the one that
# cannot be the type itself: ``bool('false')`` is truthy, hence the table above.
_QUERY_COERCERS: dict[type, Callable[[str], Any]] = {
    str: _identity_str,
    int: _parse_int,
    float: _parse_float,
    bool: _coerce_query_bool,
}


_INVALID = object()
_MISSING = object()
# While binding a body whose model can recurse: (union, id of an object or array)
# -> (result, errors recorded), so trying another branch never binds a subtree twice;
# and class -> the one plan used for it when its annotations do not resolve yet.
_BINDING: ContextVar[dict | None] = ContextVar('_BINDING', default=None)

def _is_multiple(value, step) -> bool:
    if isinstance(value, int) and isinstance(step, int):
        return value % step == 0
    quotient = value / step  # 0.3 % 0.1 is not 0 in binary floating point
    return math.isfinite(quotient) and math.isclose(quotient, round(quotient), rel_tol=4 * sys.float_info.epsilon, abs_tol=1e-9)


# annotated-types marker class name -> (attribute, holds, message, JSON Schema keyword).
# 'min'/'max' become minLength, minItems or minProperties by the schema's type.
_RULES = {
    'Gt': ('gt', operator.gt, 'must be greater than', 'exclusiveMinimum'),
    'Ge': ('ge', operator.ge, 'must be at least', 'minimum'),
    'Lt': ('lt', operator.lt, 'must be less than', 'exclusiveMaximum'),
    'Le': ('le', operator.le, 'must be at most', 'maximum'),
    'MultipleOf': ('multiple_of', _is_multiple, 'must be a multiple of', 'multipleOf'),
    'MinLen': ('min_length', lambda v, n: len(v) >= n, 'length must be at least', 'min'),
    'MaxLen': ('max_length', lambda v, n: len(v) <= n, 'length must be at most', 'max'),
}
def _constraints(metadata, annotation) -> Iterable[tuple[tuple, Any]]:
    """``(rule, bound)`` for each annotated-types marker in ``Annotated`` metadata.

    Other metadata is ignored; an annotated-types marker without a rule raises
    ``TypeError`` rather than going unenforced.
    """
    at = sys.modules.get('annotated_types')
    if at is None:  # no marker exists before its module is imported
        return
    for m in metadata:
        if isinstance(m, at.GroupedMetadata):
            yield from _constraints(m, annotation)
        elif isinstance(m, at.BaseMetadata):
            kind = type(m).__name__
            rule = _RULES.get(kind) if getattr(at, kind, None) is type(m) else None
            if rule is None:
                raise TypeError(f'unsupported constraint {m!r}')
            bound = getattr(m, rule[0])
            _validate_constraint(annotation, kind, bound)
            yield rule, bound


def _validate_constraint(annotation, kind, bound) -> None:
    origin = get_origin(annotation)
    if origin is Annotated:
        _validate_constraint(get_args(annotation)[0], kind, bound)
        return
    if origin in (Union, types.UnionType):
        for branch in get_args(annotation):
            if branch is not type(None):
                _validate_constraint(branch, kind, bound)
        return
    if kind in ('MinLen', 'MaxLen'):
        valid = (origin or annotation) in (str, bytes, list, tuple, dict) and type(bound) is int and bound >= 0
    else:
        valid = (annotation in (int, float)
                 and (type(bound) is int or type(bound) is float and math.isfinite(bound))
                 and (kind != 'MultipleOf' or bound > 0))
    if not valid:
        raise TypeError(f'invalid {kind}({bound!r}) for {annotation!r}')


def _tests(checks: tuple) -> tuple:
    """``(holds, bound, message)`` for each ``(rule, bound)`` of *checks*."""
    return tuple((holds, bound, f'{message} {bound}')
                 for (_attr, holds, message, _keyword), bound in checks)


def _checker(checks: tuple) -> Callable[[Any], str | None]:
    """``check(value)``: the message of the first of *checks* that fails, or ``None``."""
    tests = _tests(checks)

    def check(value):
        for holds, bound, message in tests:
            if not holds(value, bound):
                return message
        return None
    return check


def _unwrap_optional(ann: Any) -> Any:
    """``T | None`` / ``Optional[T]`` → ``T``; anything else unchanged."""
    origin = get_origin(ann)
    if origin is Union or origin is types.UnionType:
        non_none = [a for a in get_args(ann) if a is not type(None)]
        if len(non_none) == 1:
            return non_none[0]
    return ann


def _param_constraints(ann: Any) -> tuple:
    """Constraints of a query or path parameter, through ``| None`` and nested ``Annotated``."""
    ann = _unwrap_optional(ann)
    if get_origin(ann) is Annotated:
        base, *metadata = get_args(ann)
        return _param_constraints(base) + tuple(_constraints(metadata, base))
    return ()


def _exact(kind: type):
    def convert(value, path, errors):
        if type(value) is kind:
            return value
        errors[path] = _MESSAGES[kind]
        return _INVALID
    return convert


def _json_float(value, path, errors):
    if type(value) in (int, float):
        try:
            number = float(value)
        except OverflowError:
            number = math.inf
        if math.isfinite(number):
            return number
    errors[path] = _MESSAGES[float]
    return _INVALID


def _parsed(kind: type):
    coerce = _QUERY_COERCERS[kind]

    def convert(value, path, errors):
        try:
            return coerce(value)
        except ValueError:
            errors[path] = _MESSAGES[kind]
            return _INVALID
    return convert


def _pass(value, path, errors):
    return value


def _upload_kind(ann) -> bool | None:
    """True for multiple uploads, False for one, None for other fields."""
    if ann is UploadFile:
        return False
    if get_origin(ann) is list and get_args(ann) == (UploadFile,):
        return True
    return None


def _upload(value, path, errors):
    if type(value) is UploadFile:
        return value
    errors[path] = 'must be a file'
    return _INVALID


def _uploads(value, path, errors):
    if type(value) is list and all(type(v) is UploadFile for v in value):
        return value
    errors[path] = 'must be files'
    return _INVALID


_MESSAGES = {str: 'must be a string', int: 'must be an integer',
             float: 'must be a number', bool: 'must be a boolean'}
# {from a form: {annotation: convert}}
_SCALARS = {
    False: {str: _exact(str), int: _exact(int), float: _json_float, bool: _exact(bool)},
    True: {kind: _parsed(kind) for kind in _MESSAGES},
}


def _converter(ann: Any, form: bool, ancestors: frozenset, plan: '_Plan'):
    """``convert(value, path, errors)`` for *ann*: the converted value, or
    ``_INVALID`` after recording a message under *path* in *errors*.

    JSON values must already have the annotated type; form strings are parsed.
    """
    if get_origin(ann) is Annotated:
        base, *metadata = get_args(ann)
        convert = _converter(base, form, ancestors, plan)
        checks = tuple(_constraints(metadata, base))
        if not checks:
            return convert
        violation = _checker(checks)

        def checked(value, path, errors):
            value = convert(value, path, errors)
            if value is _INVALID or value is None:
                return value
            message = violation(value)
            if message is None:
                return value
            errors[path] = message
            return _INVALID
        return checked

    many = _upload_kind(ann)
    if many is not None:
        if not form:
            raise TypeError('an UploadFile is read by Form()')
        return _uploads if many else _upload
    scalar = _SCALARS[form].get(ann) if isinstance(ann, type) else None  # list[Annotated[...]] may be unhashable
    if scalar is not None:
        return scalar
    if dataclasses.is_dataclass(ann) and not form:
        if ann in ancestors:
            plan.recursive = True
            return partial(_bind, ann, False, None)
        child = _plan(ann, False, ancestors)
        plan.recursive |= child.recursive
        plan.resolved &= child.resolved
        return partial(_bind, ann, False, child)

    origin = get_origin(ann)
    args = get_args(ann)
    if origin is Union or origin is types.UnionType:
        outer, plan.recursive = plan.recursive, False
        branches = [_converter(a, form, ancestors, plan) for a in
                    sorted((a for a in args if a is not type(None)),
                           key=lambda a: not dataclasses.is_dataclass(a))]
        reaches_cycle, plan.recursive = plan.recursive, outer or plan.recursive
        nullable = len(branches) < len(args)
        if len(branches) == 1:
            if not nullable:
                return branches[0]
            only = branches[0]

            def optional(value, path, errors):
                if value == '' if form else value is None:
                    return None
                return only(value, path, errors)
            return optional

        def union(value, path, errors):
            if nullable and (value == '' if form else value is None):
                return None
            for branch in branches:
                result = branch(value, path, {})
                if result is not _INVALID:
                    return result
            errors[path] = 'matches no allowed type'
            return _INVALID
        if not reaches_cycle:  # a retried branch costs at most what its types allow
            return union

        def retried(value, path, errors):
            results = _BINDING.get()
            if results is None or not isinstance(value, (dict, list)):
                return union(value, path, errors)
            key = (retried, id(value))  # json.loads gives each object and array one position
            found = results.get(key)
            if found is None:
                recorded: dict = {}
                found = results[key] = (union(value, path, recorded), recorded)
            errors.update(found[1])
            return found[0]
        return retried

    if not form and (origin is list or origin is tuple):
        fixed = origin is tuple and args and args[-1] is not Ellipsis
        items = [_converter(a, form, ancestors, plan) for a in (args if fixed else args[:1])] or [_pass]

        def sequence(value, path, errors):
            if not isinstance(value, list):
                errors[path] = 'must be an array'
                return _INVALID
            if fixed and len(value) != len(items):
                errors[path] = f'must have {len(items)} items'
                return _INVALID
            out = [(items[i] if fixed else items[0])(v, f'{path}.{i}', errors)
                   for i, v in enumerate(value)]
            return _INVALID if any(v is _INVALID for v in out) else origin(out)
        return sequence

    if not form and origin is dict:
        item = _converter(args[1], form, ancestors, plan) if len(args) == 2 else _pass

        def mapping(value, path, errors):
            if not isinstance(value, dict):
                errors[path] = 'must be an object'
                return _INVALID
            items = {k: item(v, f'{path}.{k}', errors) for k, v in value.items()}
            return _INVALID if any(v is _INVALID for v in items.values()) else items
        return mapping

    if form:
        raise TypeError(f'form fields cannot be {ann!r}')
    return _pass


@dataclasses.dataclass(slots=True)
class _Plan:
    uploads: dict[str, bool] | None = None
    names: frozenset = frozenset()
    # (name, convert, required, value when a form omits it)
    fields: tuple = ()
    recursive: bool = False
    resolved: bool = True


_PLANS: dict[tuple[type, bool], _Plan] = {}


def _input_fields(cls):
    return (field for field in dataclasses.fields(cls) if field.init)


def _plan(cls: type, form: bool, ancestors: frozenset = frozenset()) -> _Plan:
    """Prepare *cls* once per input kind; unresolved annotations are retried next call."""
    plan = _PLANS.get((cls, form))
    if plan is not None:
        return plan
    plan = _Plan()
    try:
        hints = typing.get_type_hints(cls, include_extras=True)
    except Exception:
        if form:
            raise
        hints, plan.resolved = {}, False
    fields = []
    ancestors = ancestors | {cls}
    for f in _input_fields(cls):
        ann = hints.get(f.name, f.type)
        required = f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING
        base = get_args(ann)[0] if get_origin(ann) is Annotated else ann
        absent = False if form and base is bool else _MISSING
        try:
            convert = _converter(ann, form, ancestors, plan)
        except TypeError as exc:
            raise TypeError(f'{cls.__name__}.{f.name}: {exc}') from exc
        fields.append((f.name, convert, required, absent))
        if form:
            while get_origin(base := _unwrap_optional(base)) is Annotated:
                base = get_args(base)[0]
            many = _upload_kind(base)
            if many is not None:
                if plan.uploads is None:
                    plan.uploads = {}
                plan.uploads[f.name] = many
    plan.names = frozenset(f[0] for f in fields)
    plan.fields = tuple(fields)
    if plan.resolved:
        _PLANS[(cls, form)] = plan
    return plan


def _bind(cls: type, form: bool, plan: _Plan | None, data: Any, path: str, errors: dict) -> Any:
    if plan is None:  # Recursive reference to a plan still under construction.
        plan = _PLANS.get((cls, form))
        if plan is None:
            plans = _BINDING.get()
            plan = plans.get(cls) if plans is not None else None
            if plan is None:
                plan = _plan(cls, form)
                if plans is not None:
                    plans[cls] = plan
    if not isinstance(data, dict):
        errors[path] = 'must be an object'
        return _INVALID
    prefix = f'{path}.' if path else ''
    # A flag, not the size of errors: a key such as "a.b" can name a nested path.
    failed = False
    if not form:
        for key in data:
            if key not in plan.names:
                errors[prefix + key] = 'unknown field'
                failed = True
    kwargs = {}
    for name, convert, required, absent in plan.fields:
        if name in data:
            value = convert(data[name], prefix + name, errors)
            if value is _INVALID:
                failed = True
            else:
                kwargs[name] = value
        elif absent is not _MISSING:
            kwargs[name] = absent
        elif required:
            errors[prefix + name] = 'required'
            failed = True
    if failed:
        return _INVALID
    try:
        return cls(**kwargs)
    except ValidationError as exc:
        errors.update({prefix + k if k else path: m for k, m in exc.errors.items()})
    return _INVALID


def _nesting_exceeds(data: Any, raw: bytes, limit: int) -> bool:
    # Each level needs a pair of delimiters. Brackets in strings only overestimate depth.
    if len(raw) < 2 * (limit + 1) or raw.count(b'{') + raw.count(b'[') <= limit:
        return False
    stack = [iter((data,))]
    while stack:
        for value in stack[-1]:
            if isinstance(value, dict):
                value = value.values()
            elif not isinstance(value, list):
                continue
            if len(stack) > limit:
                return True
            stack.append(iter(value))
            break
        else:
            stack.pop()
    return False


def _bind_model(cls: type, data: Any, *, raw: bytes | None) -> Any:
    """Build *cls* from parsed input or raise [`ValidationError`][] with every field's error."""
    form = raw is None
    try:
        plan = _PLANS[cls, form]
    except KeyError:
        plan = _plan(cls, form)
    errors: dict[str, str] = {}
    if plan.recursive:  # never for a form, which holds no dataclasses
        limit = get_settings().json_max_nesting
        if _nesting_exceeds(data, raw, limit):
            raise ValidationError({'': f'nested more than {limit} levels'},
                                  data if isinstance(data, dict) else None)
        token = _BINDING.set({cls: plan})
        try:
            value = _bind(cls, form, plan, data, '', errors)
        finally:
            _BINDING.reset(token)
    else:
        value = _bind(cls, form, plan, data, '', errors)
    if value is _INVALID:
        raise ValidationError(errors, data if isinstance(data, dict) else None)
    return value


def _identity(value: Any) -> Any:
    return value


def _projector(ann: Any, cache: dict) -> Callable[[Any], Any]:
    """``project(value)``: *value* reduced to the fields *ann* declares, defaults
    filled, as plain JSON containers; raises TypeError for a type the converters
    cannot check."""
    if get_origin(ann) is Annotated:
        return _projector(get_args(ann)[0], cache)
    if isinstance(ann, type) and ann in _SCALARS[False]:
        return _identity
    if dataclasses.is_dataclass(ann) and isinstance(ann, type):
        if ann in cache:
            return lambda value: cache[ann](value)
        cache[ann] = None
        try:
            hints = typing.get_type_hints(ann, include_extras=True)
        except Exception as exc:
            raise TypeError(f'{ann.__name__}: {exc}') from exc
        fields = []
        for f in dataclasses.fields(ann):
            if not f.init:
                raise TypeError(f'{ann.__name__}.{f.name}: an init=False field is never checked')
            # A zero-argument callable for the default; MISSING when the field is required.
            default = f.default_factory if f.default is dataclasses.MISSING else partial(_identity, f.default)
            try:
                fields.append((f.name, _projector(hints[f.name], cache), default))
            except TypeError as exc:
                raise TypeError(f'{ann.__name__}.{f.name}: {exc}') from exc

        def project(value):
            if isinstance(value, dict):
                get = value.get
            elif dataclasses.is_dataclass(value) and not isinstance(value, type):
                get = partial(getattr, value)
            else:
                return value
            out = {}
            for name, p, default in fields:
                v = get(name, _MISSING)
                if v is _MISSING:
                    if default is dataclasses.MISSING:
                        continue
                    v = default()
                out[name] = p(v)
            return out
        cache[ann] = project
        return project
    origin, args = get_origin(ann), get_args(ann)
    if origin is Union or origin is types.UnionType:
        rest = [a for a in args if a is not type(None)]
        if len(rest) == 1:
            only = _projector(rest[0], cache)
            return lambda value: None if value is None else only(value)
        if all(_projector(a, cache) is _identity for a in rest):
            return _identity
        raise TypeError(f'cannot check a union of containers {ann!r}')
    if (origin is list or origin is tuple) and args:
        fixed = origin is tuple and args[-1] is not Ellipsis
        items = [_projector(a, cache) for a in (args if fixed else args[:1])]

        def sequence(value):
            if not isinstance(value, (list, tuple)):
                return value
            if fixed:
                return [p(v) for p, v in zip(items, value)] + list(value[len(items):])
            return [items[0](v) for v in value]
        return sequence
    if origin is dict and len(args) == 2 and args[0] is str:
        item = _projector(args[1], cache)
        return lambda value: ({k: item(v) for k, v in value.items()}
                              if isinstance(value, dict) else value)
    raise TypeError(f'cannot check {ann!r}')



def _response_fitter(model: Any) -> Callable[[Any], Any]:
    """``fit(result)``: *result* reduced to *model*'s fields and checked as input.

    The checked projection is returned, so ``__post_init__`` can refuse a result
    but never changes what is sent.  Registration raises TypeError for a model
    whose every field cannot be checked; ``fit`` raises TypeError naming only the
    model's top-level fields, never values.
    """
    many = get_origin(model) is list and len(get_args(model)) == 1
    item = get_args(model)[0] if many else model
    if not (dataclasses.is_dataclass(item) and isinstance(item, type)):
        raise TypeError(f'response_model must be a dataclass or a list of one, not {model!r}')
    project = _projector(model, {})
    convert = _converter(model, False, frozenset(), _Plan())
    names = frozenset(f.name for f in dataclasses.fields(item))

    def where(path: str) -> str:
        # Error paths are 'field...' or, for a list, '.index.field...'.  Dict keys
        # and __post_init__ error keys are data, so only declared names survive.
        segments = path.split('.')
        index, segments = (segments[1:2], segments[2:]) if many else ([], segments)
        return '.'.join(index + [segments[0] if segments and segments[0] in names else '<object>'])

    def fit(result):
        errors: dict[str, str] = {}
        projected = project(result)
        if convert(projected, '', errors) is _INVALID:
            raise TypeError(f'result does not fit response_model {model!r} at: '
                            + ', '.join(sorted({where(path) for path in errors})))
        return projected
    return fit
