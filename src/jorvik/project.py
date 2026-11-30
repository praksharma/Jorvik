"""Versioned portable project archives, numeric arrays without pickle or CAD execution."""
import hashlib
from copy import deepcopy
import json
import os
import tempfile
from pathlib import Path
import zipfile
import numpy as np
from .cad_import import FORMATS, validate_import_metadata
from .sampling_methods import METHODS, RESOLUTIONS
from .topology import validate_topology
from .regions import validate_regions
from .export import (
    ARRAY_FIELDS, EXTRA_PINN_ARRAY_FIELDS, _OPTIONAL_1D_FLOAT_FIELDS,
    _OPTIONAL_3D_VEC_FIELDS, _OPTIONAL_2D_REG_FIELDS, _OPTIONAL_3D_REG_FIELDS,
    atomic_write, validate_batch_header, validate_points, validate_tags,
)
from .normals import validate_normals
from .weights import validate_weights, validate_tangents
from .refinement import validate_distances

PROJECT_EXTENSION = ".jorvik"
PROJECT_EXTENSIONS = (PROJECT_EXTENSION, ".gsproj")
PROJECT_FILTER = "Jorvik project (*.jorvik *.gsproj)"


def without_samples(geometry, areas, state):
    """Return recipe-only copies without traversing or copying numeric buffers."""
    from .sampling_recipe import request_from_area
    result = []
    for area, status, visible in areas:
        if status == 'Generating': raise ValueError('Wait for generation to finish before saving.')
        if not isinstance(status, str) or not (status == 'Generated' or status.startswith('Not generated')):
            raise ValueError('Invalid sampling status.')
        recipe = request_from_area(area, geometry)
        recipe['requested_count'] = recipe['count']
        if 'colour' in area: recipe['colour'] = deepcopy(area['colour'])
        result.append((recipe, 'Not generated (samples omitted)' if status == 'Generated' else status, visible))
    settings = deepcopy(state)
    settings['isolate'] = False; settings['isolate_geometry'] = False
    settings['geometry_visibility']['isolatedEntities'] = None
    settings['geometry_visibility']['isolatedFaces'] = None
    return result, settings


def save_project(path, geometry, areas, state, *, include_samples=True):
    """Save a project; include_samples=False keeps CAD and recipes, without clouds.

    Input datasets/state remain unchanged. Lightweight copies retain schema 2
    with explicit Not generated recipes and a samples_omitted marker.
    """
    if type(include_samples) is not bool: raise ValueError('include_samples must be a boolean.')
    if not include_samples and geometry is not None:
        areas, state = without_samples(geometry, areas, state)
    if geometry is None:
        if areas or state != {}:
            raise ValueError('Empty projects cannot contain datasets or geometry state.')
        manifest = {'schema_version': 3, 'geometry': None, 'areas': [],
                    'state': {}, 'source_extension': None}
        def write_empty(temporary):
            with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr('manifest.json', json.dumps(manifest, allow_nan=False))
        atomic_write(path, write_empty)
        return
    validate_topology(geometry)
    validate_import_metadata(geometry)
    validate_regions(state.get('boundary_regions', []), geometry)
    if state.get('parametrisation') is not None:
        from .parametrisation import validate_setup
        validate_setup(state['parametrisation'])
        if state['parametrisation']['source_hash'] != geometry['source_hash']:
            raise ValueError('Transform setup belongs to a different geometry.')
    source = Path(geometry['source'])
    data = source.read_bytes()
    if hashlib.sha256(data).hexdigest() != geometry['source_hash']:
        raise ValueError('Source geometry changed. Reopen it before saving.')
    dep_payloads = []
    for dep in geometry.get('source_dependencies', []):
        if not isinstance(dep, dict) or not isinstance(dep.get('path'), str) or not isinstance(dep.get('sha256'), str):
            raise ValueError('Invalid .geo dependency metadata.')
        rel_posix = dep['path']
        if not rel_posix or Path(rel_posix).is_absolute() or '..' in Path(rel_posix).parts:
            raise ValueError('Invalid .geo dependency path.')
        dep_file = (source.parent / rel_posix).resolve()
        if not dep_file.is_file():
            raise ValueError(f'Included .geo dependency is missing: {rel_posix}')
        dep_bytes = dep_file.read_bytes()
        if hashlib.sha256(dep_bytes).hexdigest() != dep['sha256']:
            raise ValueError(f'Included .geo dependency changed: {rel_posix}. Reopen geometry before saving.')
        dep_payloads.append((rel_posix, dep_bytes))
    metadata = {k: v for k, v in geometry.items() if k != 'entities'}
    metadata['entities'] = [{k:v for k,v in e.items() if k != 'positions'} for e in geometry['entities']]
    records=[]
    for area, status, visible in areas:
        validate_import_metadata(area)
        for field in ('source_format', 'import_options'):
            if field in area and field in geometry and area[field] != geometry[field]:
                raise ValueError('Dataset import metadata differs from project geometry.')
        if status == 'Generating':
            raise ValueError('Wait for generation to finish before saving.')
        rec = {'area': {k:v for k,v in area.items() if k not in ARRAY_FIELDS},
               'status':status,'visible':visible,'has_normals':status == 'Generated' and 'normals' in area}
        if status == 'Generated':
            if 'weights' in area: rec['has_weights'] = True
            if 'tangents' in area: rec['has_tangents'] = True
            if 'boundary_distances' in area: rec['has_distances'] = True
            extra_present = [f for f in EXTRA_PINN_ARRAY_FIELDS if f in area and area[f] is not None]
            if extra_present:
                rec['extra_arrays'] = extra_present
        records.append(rec)
    generated = [area for area, status, _ in areas if status == 'Generated']
    generated_labels, source_identity = set(), None
    for area in generated:
        _, source_identity, _ = validate_batch_header(area, generated_labels, source_identity)
    manifest={'schema_version':2,'geometry':metadata,'areas':records,'state':state,
              'source_extension':source.suffix.lower()}
    if not include_samples:
        manifest['samples_omitted'] = True
        validate_state(geometry, records, state)
    def write(temporary):
        with zipfile.ZipFile(temporary,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=3) as archive:
            archive.writestr('manifest.json',json.dumps(manifest,ensure_ascii=False,allow_nan=False))
            archive.writestr('source/model'+source.suffix.lower(),data)
            for rel_posix, dep_bytes in dep_payloads:
                archive.writestr('source_deps/'+rel_posix, dep_bytes)
            def array(name,value):
                with archive.open(name,'w',force_zip64=True) as stream:
                    np.save(stream,np.asarray(value),allow_pickle=False)
            for i,entity in enumerate(geometry['entities']):
                array(f'geometry/{i}.npy',np.asarray(entity['positions'],dtype=np.float64))
            for i,(area,status,_) in enumerate(areas):
                if status=='Generated':
                    points = validate_points(area)
                    array(f'areas/{i}_coordinates.npy',points)
                    del points
                    tags = validate_tags(area)
                    tags_i32 = tags.astype(np.int32, copy=False)
                    del tags
                    array(f'areas/{i}_tags.npy',tags_i32)
                    normals = validate_normals(area, tags=tags_i32)
                    del tags_i32
                    if normals is not None:
                        array(f'areas/{i}_normals.npy',normals)
                        del normals
                    weights = validate_weights(area)
                    if weights is not None:
                        array(f'areas/{i}_weights.npy',weights)
                        del weights
                    tangents = validate_tangents(area)
                    if tangents is not None:
                        array(f'areas/{i}_tangents.npy',tangents)
                        del tangents
                    distances = validate_distances(area)
                    if distances is not None:
                        array(f'areas/{i}_distances.npy',distances)
                        del distances
                    for field in EXTRA_PINN_ARRAY_FIELDS:
                        if field in area and area[field] is not None:
                            dt = np.int32 if field == 'time_window_index' else np.float64
                            array(f'areas/{i}_{field}.npy', np.asarray(area[field], dtype=dt))
    atomic_write(path,write)


def create_empty_project(path, *, overwrite=False):
    """Create a geometry-free .jorvik document without Qt; refuse replacement by default.

    Return the path. Both creation and explicit replacement are atomic. Existing
    project readers continue to accept populated schema 1/2 documents unchanged.
    """
    path = Path(path)
    if path.suffix.lower() not in PROJECT_EXTENSIONS:
        raise ValueError('Choose a Jorvik project (.jorvik or legacy .gsproj) file.')
    if overwrite:
        save_project(path, None, [], {})
    else:
        # Publish a complete archive with an exclusive hard link. Unlike a prior
        # exists() check plus replace(), this cannot clobber a concurrent creator.
        with tempfile.TemporaryDirectory(prefix='.jorvik-create-', dir=path.parent) as directory:
            temporary = Path(directory) / ('empty' + PROJECT_EXTENSION)
            save_project(temporary, None, [], {})
            os.link(temporary, path)
    return path


def extract_project_sources(path, target_dir):
    """Extract the verified main CAD source and any bundled .geo dependencies into target_dir."""
    manifest, source = load_project(path)
    geometry = manifest['geometry']
    if geometry is None:
        return None
    target_dir = Path(target_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    main_name = Path(geometry['name']).name if geometry.get('source_dependencies') else ('model' + manifest['source_extension'])
    main_path = target_dir / main_name
    main_path.write_bytes(source)
    if geometry.get('source_dependencies'):
        with zipfile.ZipFile(path) as archive:
            for dep in geometry['source_dependencies']:
                rel_posix = dep['path']
                dest = (target_dir / rel_posix).resolve()
                if not dest.is_relative_to(target_dir):
                    raise ValueError('Invalid .geo dependency extraction target.')
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(archive.read('source_deps/' + rel_posix))
    return main_path


def load_project(path, *, as_numpy=False):
    """Fully validate before returning a candidate; never mutate the active project."""
    if type(as_numpy) is not bool:
        raise ValueError('as_numpy must be a boolean.')
    with zipfile.ZipFile(path) as archive:
        manifest=json.loads(archive.read('manifest.json'))
        if not isinstance(manifest, dict) or manifest.get('schema_version') not in (1, 2, 3):
            raise ValueError('Unsupported Jorvik project version.')
        if manifest.get('schema_version') == 3 and manifest.get('geometry', 'missing') is None:
            if (manifest.get('areas') != [] or manifest.get('state') != {}
                    or 'source_extension' not in manifest or manifest['source_extension'] is not None
                    or archive.namelist() != ['manifest.json']):
                raise ValueError('Invalid empty project document.')
            return manifest, None
        if 'samples_omitted' in manifest and type(manifest['samples_omitted']) is not bool:
            raise ValueError('Invalid omitted-sample marker.')
        if manifest.get('samples_omitted') and (any(name.startswith('areas/') for name in archive.namelist())
                or any(record.get('status') == 'Generated' or type(record.get('has_normals')) is not bool
                       or record['has_normals'] for record in manifest['areas'])):
            raise ValueError('A lightweight project must not contain generated sample arrays.')
        extension=manifest['source_extension']
        if extension not in FORMATS:
            raise ValueError('Unsupported geometry format in project.')
        source=archive.read('source/model'+extension)
        geometry=manifest['geometry']
        validate_import_metadata(geometry)
        if geometry.get('source_format', FORMATS[extension]) != FORMATS[extension]:
            raise ValueError('Project source format differs from its embedded geometry.')
        if hashlib.sha256(source).hexdigest()!=geometry['source_hash']:
            raise ValueError('Project geometry checksum does not match.')
        for dep in geometry.get('source_dependencies', []):
            if not isinstance(dep, dict) or not isinstance(dep.get('path'), str) or not isinstance(dep.get('sha256'), str):
                raise ValueError('Invalid .geo dependency metadata in project.')
            rel_posix = dep['path']
            if not rel_posix or Path(rel_posix).is_absolute() or '..' in Path(rel_posix).parts:
                raise ValueError('Invalid .geo dependency path in project.')
            archive_member = 'source_deps/' + rel_posix
            if archive_member not in archive.namelist():
                raise ValueError(f'Bundled .geo dependency is missing from project archive: {rel_posix}')
            dep_bytes = archive.read(archive_member)
            if hashlib.sha256(dep_bytes).hexdigest() != dep['sha256']:
                raise ValueError('Project .geo dependency checksum does not match.')
        def array(name):
            with archive.open(name) as stream:
                return np.load(stream,allow_pickle=False)
        keys=set()
        for i,entity in enumerate(geometry['entities']):
            key=(entity['dimension'],entity['tag'])
            if key in keys or key[0] not in (1,2) or key[1]<=0:
                raise ValueError('Invalid geometry entity in project.')
            keys.add(key)
            points=array(f'geometry/{i}.npy')
            if points.ndim!=1 or len(points)%3 or not np.isfinite(points).all():
                raise ValueError('Invalid display coordinates in project.')
            entity['positions']=points.tolist()
        labels=set();generated_labels=set();source_identity=None
        for i,record in enumerate(manifest['areas']):
            area=record['area'];label=area['label'];status=record['status']
            validate_import_metadata(area)
            for field in ('source_format', 'import_options'):
                if field in area and field in geometry and area[field] != geometry[field]:
                    raise ValueError('Dataset import metadata differs from project geometry.')
            if not isinstance(label,str) or not label.strip() or label in labels:
                raise ValueError('Invalid or duplicate region label in project.')
            labels.add(label)
            if status=='Generating' or not (status=='Generated' or status.startswith('Not generated')):
                raise ValueError('Invalid sampling status in project.')
            if area['method'] not in METHODS:
                raise ValueError('Unknown sampling method in project.')
            if area['document']!=geometry['document'] or area['source_hash']!=geometry['source_hash']:
                raise ValueError('Region belongs to another geometry.')
            if status=='Generated':
                _, source_identity, _ = validate_batch_header(area, generated_labels, source_identity)
                if type(record.get('has_normals', False)) is not bool:
                    raise ValueError('Invalid saved normal availability.')
                if area['entity_dimension'] != 3 and not {tuple(e) for e in area['entities']}<=keys:
                    raise ValueError('Region references missing geometry entities.')
                points = validate_points(area, array(f'areas/{i}_coordinates.npy'))
                area['coordinates'] = points if as_numpy else points.tolist()
                del points
                tags = validate_tags(area, array(f'areas/{i}_tags.npy'))
                area['entity_tags'] = tags if as_numpy else tags.tolist()
                raw_normals = array(f'areas/{i}_normals.npy') if record.get('has_normals') else None
                normals = validate_normals(area, normals=raw_normals, tags=tags)
                del tags, raw_normals
                if normals is not None:
                    area['normals'] = normals if as_numpy else normals.tolist()
                    del normals
                raw_weights = array(f'areas/{i}_weights.npy') if record.get('has_weights') else None
                raw_tangents = array(f'areas/{i}_tangents.npy') if record.get('has_tangents') else None
                weights = validate_weights(area, weights=raw_weights, tangents=raw_tangents)
                del raw_weights
                if weights is not None:
                    area['weights'] = weights if as_numpy else weights.tolist()
                    del weights
                if raw_tangents is not None:
                    tangents = validate_tangents(area, tangents=raw_tangents)
                    del raw_tangents
                    area['tangents'] = tangents if as_numpy else tangents.tolist()
                    del tangents
                raw_distances = array(f'areas/{i}_distances.npy') if record.get('has_distances') else None
                distances = validate_distances(area, distances=raw_distances)
                del raw_distances
                if distances is not None:
                    area['boundary_distances'] = distances if as_numpy else distances.tolist()
                    del distances
                for field in record.get('extra_arrays', []):
                    if field not in EXTRA_PINN_ARRAY_FIELDS:
                        raise ValueError(f'Unsupported saved array field in project: {field}')
                    raw_arr = array(f'areas/{i}_{field}.npy')
                    if field == 'time_window_index':
                        arr_checked = np.asarray(raw_arr, dtype=np.int32)
                        if arr_checked.shape != (area['count'],):
                            raise ValueError(f'Invalid saved {field} array shape in project.')
                    else:
                        arr_checked = np.asarray(raw_arr, dtype=np.float64)
                        if not np.isfinite(arr_checked).all():
                            raise ValueError(f'Non-finite values in saved {field} array in project.')
                        if field in _OPTIONAL_1D_FLOAT_FIELDS and arr_checked.shape != (area['count'],):
                            raise ValueError(f'Invalid saved {field} array shape in project.')
                        elif field in _OPTIONAL_3D_VEC_FIELDS and arr_checked.shape != (area['count'], 3):
                            raise ValueError(f'Invalid saved {field} array shape in project.')
                        elif field in _OPTIONAL_2D_REG_FIELDS:
                            k_reg = len(area.get('adf_region_labels', []))
                            if arr_checked.shape != (area['count'], k_reg):
                                raise ValueError(f'Invalid saved {field} array shape in project.')
                        elif field in _OPTIONAL_3D_REG_FIELDS:
                            k_reg = len(area.get('adf_region_labels', []))
                            if arr_checked.shape != (area['count'], k_reg, 3):
                                raise ValueError(f'Invalid saved {field} array shape in project.')
                    area[field] = arr_checked if as_numpy else arr_checked.tolist()
                    del raw_arr, arr_checked
        if manifest.get('samples_omitted'):
            from .sampling_recipe import request_from_area
            for record in manifest['areas']:
                area = record['area']
                if any(key in area for key in (*ARRAY_FIELDS, 'normal_planes')):
                    raise ValueError('A lightweight project must contain recipes only.')
                request_from_area(area, geometry)
        # UI state is checked independently and rejected before replacing the workspace.
        state=manifest['state']
        if not {tuple(e) for e in state.get('selection',[])}<=keys:
            raise ValueError('Saved selection references missing entities.')
        validate_state(geometry,manifest['areas'],state)
        return manifest,source


def validate_state(geometry, areas, state):
    """Reject corrupt UI recipes before any widgets or current data are replaced."""
    validate_topology(geometry)
    regions = state.get('boundary_regions', [])
    validate_regions(regions, geometry)
    for record in areas:
        area = record['area']
        if 'boundary_region' in area:
            snapshot = area['boundary_region']
            validate_regions([snapshot], geometry)
            if sorted(snapshot['entities']) != sorted(area['entities']):
                raise ValueError('Saved boundary region differs from sampling target.')
    if not isinstance(geometry['source'],str) or not isinstance(geometry['name'],str) or geometry['dimension'] not in (2,3):
        raise ValueError('Invalid geometry metadata.')
    for entity in geometry['entities']:
        if not isinstance(entity['type'],str) or not isinstance(entity['boundary'],list) or not isinstance(entity['groups'],list):
            raise ValueError('Invalid geometry topology metadata.')
        expected=9 if entity['dimension']==2 else 6
        if len(entity['positions'])%expected:
            raise ValueError('Invalid display primitives.')
    for group in geometry['groups']:
        if group['dimension'] not in (0,1,2,3) or not isinstance(group['entities'],list) or not isinstance(group['name'],str):
            raise ValueError('Invalid group metadata.')
    if 'recovery_origin' in state and state['recovery_origin'] is not None and not isinstance(state['recovery_origin'], str):
        raise ValueError('Invalid recovery project reference.')
    labels={r['area']['label'] for r in areas}
    if state.get('selected_area') is not None and state['selected_area'] not in labels:
        raise ValueError('Missing selected area.')
    if state.get('isolate') and not any(r['area']['label']==state.get('selected_area') and r['status']=='Generated' for r in areas):
        raise ValueError('Invalid isolated region.')
    if state.get('mode') not in ('face','edge'):
        raise ValueError('Invalid selection mode.')
    for key in ('show_points','through','show_grid','show_axes','isolate','isolate_geometry'):
        if type(state[key]) is not bool:raise ValueError('Invalid visibility settings.')
    if type(state['point_size']) is not int or not 3<=state['point_size']<=16:
        raise ValueError('Invalid point size.')
    visibility=state['geometry_visibility']
    for key in ('geometry','faces','edges'):
        if type(visibility[key]) is not bool:raise ValueError('Invalid geometry visibility.')
    face_tags={e['tag'] for e in geometry['entities'] if e['dimension']==2}
    if not set(visibility['hiddenFaces'])<=face_tags or (visibility['isolatedFaces'] is not None and not set(visibility['isolatedFaces'])<=face_tags):
        raise ValueError('Missing visible/hidden face.')
    isolated=visibility.get('isolatedEntities')
    keys={(e['dimension'],e['tag']) for e in geometry['entities']}
    if isolated is not None and not {tuple(e) for e in isolated}<=keys:raise ValueError('Invalid isolated geometry.')
    controls=state['controls']
    if controls['method'] not in METHODS or controls['compute_mode'] not in ('multicore','reproducible') or controls['resolution'] not in RESOLUTIONS:
        raise ValueError('Invalid saved sampling settings.')
    for field,low,high in [('count',1,50000),('seed',0,2147483647),('cpu_threads',1,64)]:
        if type(controls[field]) is not int or not low<=controls[field]<=high:raise ValueError('Invalid sampling '+field)
    if not isinstance(controls['label'],str):raise ValueError('Invalid next dataset label.')
    if controls['target'] not in ('selection','interior') and not isinstance(controls['target'],dict):raise ValueError('Invalid target.')
    if isinstance(controls['target'], dict) and 'region_id' in controls['target']:
        if controls['target']['region_id'] not in {r['id'] for r in regions}:
            raise ValueError('Saved sampling target references a missing boundary region.')
    camera=state.get('camera')
    if camera:
        for key in ('position','target','up'):
            values=np.asarray(camera[key],dtype=float)
            if values.shape!=(3,) or not np.isfinite(values).all():raise ValueError('Invalid camera state.')
        if not np.isfinite([camera['near'],camera['far']]).all() or not 0<camera['near']<camera['far']:
            raise ValueError('Invalid camera clipping range.')
    if state.get('layout'):
        bytes.fromhex(state['layout'])
    setup=state.get('parametrisation')
    if setup is not None:
        from .parametrisation import validate_setup
        validate_setup(setup)
        if setup['source_hash'] != geometry['source_hash'] or not set(setup['regions']) <= labels:
            raise ValueError('Invalid parametrisation references or values.')
        for step in setup.get('region_transforms', []):
            if not set(step.get('regions', [])) <= labels:
                raise ValueError('Invalid parametrisation references or values.')
        if 'design' in setup:
            from .parameter_design import parse_region_target
            for param in setup['design'].get('parameters', []):
                parsed = parse_region_target(param.get('target'))
                if parsed is not None and parsed[0] not in labels:
                    raise ValueError('Invalid parametrisation references or values.')
