"""Shared animation references in the public 3D catalogue."""
import json
import math


_row_key = json.JSONEncoder(sort_keys=True, separators=(',', ':'), allow_nan=False).encode


class _Table:
    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.indices: dict[str, int] = {}

    def add(self, row: dict) -> int:
        key = _row_key(row)
        if key not in self.indices:
            self.indices[key] = len(self.rows)
            self.rows.append(row)
        return self.indices[key]


def compact_animations(catalogue: dict) -> dict:
    """Share skeletal assets and native timings independently of mesh names."""
    assets, events, curves = _Table(), _Table(), _Table()
    bindings: list[list] = []
    indices: dict[str, int] = {}

    def bind(animation: dict) -> list:
        asset = animation.copy()
        binding = asset.pop('eventBinding', None)
        clip = assets.add(asset)
        if binding is None:
            return [clip]
        callbacks = binding.copy()
        targets = []
        for curve in callbacks.pop('visibility'):
            samples = curve.copy()
            name = samples.pop('meshName')
            targets.append([name, curves.add(samples)])
        return [clip, events.add(callbacks), targets]

    def actor(model: dict) -> dict:
        references = []
        for animation in model['animations']:
            key = _row_key(animation)
            if key not in indices:
                indices[key] = len(bindings)
                bindings.append(bind(animation))
            references.append(indices[key])
        result = {**model, 'animations': references}
        if 'additionalActor' in model:
            child = model['additionalActor']
            result['additionalActor'] = {**child, 'model': actor(child['model'])}
        return result

    models = {identity: actor(model) for identity, model in catalogue['models'].items()}
    return {**catalogue, 'schemaVersion': 5, 'models': models, 'animationAssets': assets.rows,
            'animationEvents': events.rows, 'visibilityCurves': curves.rows, 'animationBindings': bindings}


def animation_tables(catalogue: dict) -> tuple[list[dict] | None, list[list] | None]:
    """Read shared clips and check their bindings without copying animation data."""
    version = catalogue.get('schemaVersion')
    if version != 5 and 'animationAssets' not in catalogue:
        return None, None
    assets = catalogue.get('animationAssets')
    if version not in (4, 5) or not isinstance(assets, list) or any(not isinstance(a, dict) for a in assets):
        raise ValueError('Invalid shared animation table')
    if version == 4:
        return assets, None
    events, curves, bindings = (catalogue.get(k) for k in ('animationEvents', 'visibilityCurves', 'animationBindings'))
    if not all(isinstance(table, list) for table in (events, curves, bindings)):
        raise ValueError('Missing shared animation data')

    used_events, used_curves = set(), set()
    for row in bindings:
        if not isinstance(row, list) or len(row) not in (1, 3):
            raise ValueError('Invalid animation binding')
        _check_index(row[0], assets)
        if len(row) == 1:
            continue
        _check_index(row[1], events)
        used_events.add(row[1])
        if not isinstance(row[2], list):
            raise ValueError('Invalid visibility targets')
        for name, index in row[2]:
            if not isinstance(name, str) or not name:
                raise ValueError('Invalid visibility target')
            _check_index(index, curves)
            used_curves.add(index)
    for index in used_events:
        _check_events(events[index])
    for index in used_curves:
        _check_curve(curves[index])
    return assets, bindings


def _check_index(index: int, table: list) -> None:
    if type(index) is not int or not 0 <= index < len(table):
        raise ValueError('Invalid shared animation index')


def _check_events(binding: dict) -> None:
    if (not isinstance(binding, dict) or type(binding.get('version')) is not int
            or binding['version'] != 2 or not isinstance(binding.get('events'), list)):
        raise ValueError('Invalid native animation event binding')
    previous = 0
    for event in binding['events']:
        if not isinstance(event, dict) or type(event.get('frame')) is not int or event['frame'] < previous:
            raise ValueError('Invalid native event frame')
        previous = event['frame']
        kind = event.get('type')
        if kind == 'EyeSet':
            valid = (event.get('state') in ('Open', 'Closed', 'Happy', 'Frown', 'None')
                     and type(event.get('enableBlink')) is bool)
        elif kind == 'Emitter':
            valid = isinstance(event.get('effect'), str) and bool(event['effect'])
        else:
            valid = False
        if not valid:
            raise ValueError('Invalid native animation event')


def _check_curve(curve: dict) -> None:
    if (not isinstance(curve, dict) or not isinstance(curve.get('times'), list)
            or not isinstance(curve.get('values'), list) or not curve['times']
            or len(curve['times']) != len(curve['values']) or curve['times'][0] != 0):
        raise ValueError('Invalid native visibility curve')
    previous = -1
    for time, value in zip(curve['times'], curve['values']):
        if (type(time) not in (int, float) or not math.isfinite(time)
                or time <= previous or type(value) is not bool):
            raise ValueError('Invalid native visibility curve')
        previous = time


def check_event_binding(binding: dict) -> None:
    """Older references store the mesh name and samples together."""
    _check_events(binding)
    if not isinstance(binding.get('visibility'), list):
        raise ValueError('Invalid native animation event binding')
    for curve in binding['visibility']:
        _check_curve(curve)
        if not isinstance(curve.get('meshName'), str) or not curve['meshName']:
            raise ValueError('Invalid visibility target')


def animation_assets(catalogue: dict) -> list[dict] | None:
    """Expand model-specific events for readers that need full animation references."""
    assets, bindings = animation_tables(catalogue)
    if bindings is None:
        return assets
    events, curves = catalogue['animationEvents'], catalogue['visibilityCurves']
    result = []
    for row in bindings:
        clip = assets[row[0]]
        if len(row) == 3:
            visibility = [{**curves[index], 'meshName': name} for name, index in row[2]]
            clip = {**clip, 'eventBinding': {**events[row[1]], 'visibility': visibility}}
        result.append(clip)
    return result


def resolve_animation(reference: object, assets: list[dict] | None) -> dict:
    if type(reference) is int and assets is not None and 0 <= reference < len(assets):
        return assets[reference]
    if isinstance(reference, dict):
        return reference
    raise ValueError('Invalid animation reference or table index')
