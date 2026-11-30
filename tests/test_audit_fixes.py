"""Regression tests for the 38 verified bugs and issues identified in the audit."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np
import xarray as xr

from jorvik.adaptive import (
    adaptive_residual_augment,
    adaptive_residual_resample,
    detect_singular_junctions,
    sample_with_singularity_refinement,
)
from jorvik.adf import attach_adf_to_batch, evaluate_adf_bundle
from jorvik.cad_import import detect_coordinate_units
from jorvik.cad_regeneration import apply_geo_overrides_text, discover_geo_parameters, regenerate_batches
from jorvik.convergence import mesh_convergence_report, validate_trimming_and_containment
from jorvik.differential_geometry import attach_differential_geometry
from jorvik.export import ARRAY_FIELDS, EXTRA_PINN_ARRAY_FIELDS, export_samples, to_xarray
from jorvik.geometry import load_geometry
from jorvik.history import copy_records
from jorvik.paired import _rotation_matrix, sample_internal_interface, sample_periodic_pair
from jorvik.parameter_design import generate_configurations
from jorvik.parametrisation import transform_batches, validate_setup
from jorvik.project import load_project, save_project
from jorvik.regions import put_region
from jorvik.sampling import sample_geometry, sample_geometry_batch
from jorvik.sampling_recipe import bind_recipe, create_recipe, request_from_area
from jorvik.spacetime import attach_spacetime
from jorvik.sweep_container import export_consolidated_sweep, load_consolidated_sweep, to_datatree
from jorvik.sweep_export import export_sweep, input_fingerprint, resume_sweep
from jorvik.sweep_results import iter_sweep_datasets
from test_affine_transforms import affine_setup
from test_project import FIXTURE, state


def _req(geometry, label, target, entities, count=32, method='sobol', seed=42):
    base = {
        key: geometry[key]
        for key in ('source', 'source_hash', 'document', 'source_format', 'import_options', 'coordinate_units')
        if key in geometry
    }
    base.update(
        label=label,
        target=target,
        entities=entities,
        method=method,
        count=count,
        seed=seed,
        resolution=32,
        compute_mode='reproducible',
        cpu_threads=1,
    )
    return base


class AuditFixesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.annulus = load_geometry(FIXTURE)

    def test_h1_pinn_arrays_round_trip_project_sweeps_datatree_and_history(self):
        geom = self.annulus
        regions = put_region([], geom, 'inner', [[1, 1], [1, 2], [1, 3], [1, 4]], '#41c4b8')
        regions = put_region(regions, geom, 'outer', [[1, 5], [1, 6], [1, 7], [1, 8]], '#ffc857')
        req = _req(geom, 'wall', 'region', regions[0]['entities'], count=24)
        req['boundary_region'] = regions[0]
        req['include_differential_geometry'] = True
        req['include_adf'] = True
        req['adf_regions'] = [{'label': r['label'], 'entities': r['entities']} for r in regions]
        req['spacetime'] = {'enabled': True, 'time_bounds': [0.0, 2.0], 'causal_windows': 4}
        batch = sample_geometry(req)
        batch['colour'] = '#41c4b8'

        # Verify history.copy_records shares all PINN array buffers by identity
        snap = copy_records(batch)
        for field in ('coordinates', 'adf_distances', 'region_adf_distances', 'transfinite_weights', 'tangent_u', 'times'):
            self.assertIs(snap[field], batch[field])

        # Verify input_fingerprint changes when any PINN array value changes
        fp1 = input_fingerprint([batch])
        altered = deepcopy(batch)
        altered['adf_distances'][0] += 1.0
        self.assertNotEqual(fp1, input_fingerprint([altered]))

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Full .jorvik project save/load preserves all PINN array fields
            proj_path = root / 'pinn.jorvik'
            st = state()
            st['selected_area'] = 'wall'
            st['boundary_regions'] = regions
            save_project(proj_path, geom, [(batch, 'Generated', True)], st)
            loaded_manifest, _ = load_project(proj_path)
            restored = loaded_manifest['areas'][0]['area']
            for field in ('adf_distances', 'adf_gradients', 'region_adf_distances', 'region_adf_gradients',
                          'transfinite_weights', 'transfinite_weight_gradients', 'tangent_u', 'tangent_v',
                          'principal_curvature_1', 'mean_curvature', 'times', 'time_window_index', 'spacetime_weights'):
                self.assertIn(field, restored)
                self.assertTrue(np.allclose(restored[field], batch[field]))

            # 2. Sweep export, iter_sweep_datasets, to_datatree, and consolidated sweep preserve PINN arrays
            base = affine_setup(source_hash=geom['source_hash'], scope='domain', regions=[])
            design = {
                'schema_version': 1,
                'method': 'cartesian',
                'seed': 42,
                'parameters': [{
                    'name': 'tx', 'target': 'translation_x', 'unit': 'source',
                    'reference': 0.0, 'mode': 'values', 'values': [0.0, 1.0],
                }],
            }
            base['design'] = design
            configs = generate_configurations(base, design)
            sweep_dir = root / 'sweep_out'
            export_sweep([batch], base, configs, sweep_dir, file_format='nc', consolidated=True)
            yielded = list(iter_sweep_datasets(sweep_dir, require_integrity=True))
            self.assertEqual(len(yielded), 2)
            for item in yielded:
                ds_batch = item['datasets'][0]
                for field in ('adf_distances', 'transfinite_weights', 'tangent_u', 'mean_curvature', 'times', 'spacetime_weights'):
                    self.assertIn(field, ds_batch)
            tree = to_datatree(sweep_dir, require_integrity=True)
            reg_ds = tree['/regions/wall'].to_dataset()
            for field in ('tangents', 'adf_distances', 'transfinite_weights', 'tangent_u', 'times', 'spacetime_weights'):
                self.assertIn(field, reg_ds)
            bundle_tree = load_consolidated_sweep(sweep_dir / 'sweep_bundle.nc')
            bundle_reg_ds = bundle_tree['/regions/wall'].to_dataset()
            for field in ('tangents', 'adf_distances', 'transfinite_weights', 'tangent_u', 'times', 'spacetime_weights'):
                self.assertIn(field, bundle_reg_ds)

    def test_h2_internal_interface_and_pinn_enrichments_in_recipes_and_regeneration(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            blocks_geo = root / 'blocks.geo'
            blocks_geo.write_text(
                'SetFactory("OpenCASCADE");\n'
                'w = 1.0;\n'
                'Box(1) = {0, 0, 0, w, 1, 1};\n'
                'Box(2) = {w, 0, 0, w, 1, 1};\n'
                'BooleanFragments{ Volume{1}; Delete; }{ Volume{2}; Delete; }\n'
            )
            geom = load_geometry(blocks_geo)
            iface_faces = geom['assembly']['shared_interface_faces']
            req = _req(geom, 'iface', 'entities', [[2, int(t)] for t in iface_faces], count=16)
            req['internal_interface'] = True
            req['include_differential_geometry'] = True
            req['spacetime'] = {'enabled': True, 'time_bounds': [0.0, 1.0], 'causal_windows': 4}

            recipe = create_recipe(req)
            self.assertTrue(recipe['sampling']['internal_interface'])
            self.assertTrue(recipe['sampling']['include_differential_geometry'])
            bound = bind_recipe(recipe, geom)
            batch = sample_geometry(bound)
            self.assertIn('partner_normals', batch)
            self.assertIn('tangent_u', batch)
            self.assertIn('times', batch)

            # Lightweight project save/load and request_from_area
            restored_req = request_from_area(batch, geom)
            self.assertTrue(restored_req['internal_interface'])
            self.assertTrue(restored_req['include_differential_geometry'])
            self.assertIn('spacetime', restored_req)

            # CAD regeneration preserves internal_interface and PINN enrichments
            regen_batches, _ = regenerate_batches([batch], {'w': 1.5}, base_geometry=geom)
            self.assertIn('partner_normals', regen_batches[0])
            self.assertIn('tangent_u', regen_batches[0])
            self.assertIn('times', regen_batches[0])

    def test_h3_l1_periodic_pair_with_region_rotation_and_pinn_tensors(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rect_geo = root / 'rect.geo'
            rect_geo.write_text(
                'Point(1) = {0, 0, 0, 0.2};\n'
                'Point(2) = {2, 0, 0, 0.2};\n'
                'Point(3) = {2, 2, 0, 0.2};\n'
                'Point(4) = {0, 2, 0, 0.2};\n'
                'Line(1) = {1, 2};\n'
                'Line(2) = {2, 3};\n'
                'Line(3) = {3, 4};\n'
                'Line(4) = {4, 1};\n'
                'Curve Loop(1) = {1, 2, 3, 4};\n'
                'Plane Surface(1) = {1};\n'
            )
            geom = load_geometry(rect_geo)
            regions = put_region([], geom, 'left_reg', [[1, 4]], '#41c4b8')
            src_req = _req(geom, 'left_wall', 'region', [[1, 4]], count=20)
            src_req['boundary_region'] = regions[0]
            src_req['include_differential_geometry'] = True
            src_req['include_adf'] = True
            src_req['spacetime'] = {'enabled': True, 'time_bounds': [0.0, 1.0], 'causal_windows': 4}
            src_req['periodic_partner'] = {'entities': [[1, 2]], 'target_label': 'right_wall', 'translation': 'auto'}

            pair = sample_geometry_batch([src_req])
            self.assertEqual(len(pair), 2)
            src_b, tgt_b = pair
            self.assertNotIn('boundary_region', tgt_b)
            self.assertEqual(tgt_b['target'], 'selection')
            self.assertEqual(src_b['times'], tgt_b['times'])

            # Saving a lightweight project with both src_b and tgt_b succeeds without boundary_region mismatch
            st = state()
            st['selected_area'] = 'left_wall'
            st['boundary_regions'] = regions
            light_path = root / 'periodic_light.jorvik'
            save_project(light_path, geom, [(src_b, 'Generated', True), (tgt_b, 'Generated', True)], st, include_samples=False)
            loaded, _ = load_project(light_path)
            self.assertEqual(len(loaded['areas']), 2)

            # L1: _rotation_matrix accepts both 'deg' and 'degrees'
            self.assertTrue(np.allclose(_rotation_matrix([0, 0, 1], 90, 'deg'), _rotation_matrix([0, 0, 1], 90, 'degrees')))
            self.assertTrue(np.allclose(_rotation_matrix([0, 0, 1], 1.0, 'rad'), _rotation_matrix([0, 0, 1], 1.0, 'radians')))
            with self.assertRaises(ValueError):
                _rotation_matrix([0, 0, 1], 90, 'grad')

    def test_h4_adaptive_and_spacetime_preserve_1d_tangents_and_export(self):
        geom = self.annulus
        req = _req(geom, 'edge_adapt', 'selection', [[1, 1], [1, 2]], count=20)
        sing_b = sample_with_singularity_refinement(geom, req, bias=4.0, decay=0.15)
        self.assertEqual(len(sing_b['tangents']), 20)
        ds1 = to_xarray([sing_b])
        ds1.close()

        probes = np.asarray(sing_b['coordinates'], dtype=np.float64)
        residuals = np.linspace(0.1, 2.0, len(probes))
        rad_b = adaptive_residual_resample(req, probes, residuals)
        self.assertEqual(len(rad_b['tangents']), 20)
        ds2 = to_xarray([rad_b])
        ds2.close()

        cand_req = _req(geom, 'edge_cand', 'selection', [[1, 1], [1, 2]], count=16, seed=99)
        cand_b = sample_geometry(cand_req)
        rar_b = adaptive_residual_augment(sing_b, cand_b, np.ones(16), add_count=5)
        self.assertEqual(len(rar_b['tangents']), 25)
        ds3 = to_xarray([rar_b])
        ds3.close()

        st_b = attach_spacetime(sing_b, time_bounds=(0.0, 1.0), sort_by_time=True)
        self.assertEqual(len(st_b['tangents']), 20)
        self.assertEqual(len(st_b['singularity_distances']), 20)
        ds4 = to_xarray([st_b])
        ds4.close()

    def test_h5_adf_single_region_smooth_join_and_interior_without_all_entities(self):
        geom = self.annulus
        # Calling sample_geometry with target='interior' and include_adf=True without all_entities must succeed
        int_req = _req(geom, 'int_adf', 'interior', [], count=16)
        int_req['include_adf'] = True
        int_batch = sample_geometry(int_req)
        self.assertEqual(int_batch['adf_status'], 'available')
        self.assertEqual(len(int_batch['adf_distances']), 16)

        # Single multi-entity region uses r_equivalence_join rather than hard min (respecting order=p)
        single_reg = [{'label': 'two_arcs', 'entities': [[1, 1], [1, 5]]}]
        pt = np.array([[0.75, 0.0, 0.0]], dtype=np.float64)
        b_p2 = evaluate_adf_bundle(geom, pt, regions=single_reg, order=2.0)
        b_p4 = evaluate_adf_bundle(geom, pt, regions=single_reg, order=4.0)
        self.assertNotAlmostEqual(b_p2['global_adf'][0], b_p4['global_adf'][0], places=4)

    def test_h6_transform_batches_transports_and_invalidates_adf_and_spacetime(self):
        geom = self.annulus
        regions = [
            {'label': 'inner', 'entities': [[1, 1], [1, 2], [1, 3], [1, 4]]},
            {'label': 'outer', 'entities': [[1, 5], [1, 6], [1, 7], [1, 8]]},
        ]
        req = _req(geom, 'dom', 'interior', [], count=16)
        req['include_adf'] = True
        req['adf_regions'] = regions
        req['spacetime'] = {'enabled': True, 'time_bounds': [0.0, 2.0], 'causal_windows': 4}
        batch = sample_geometry(req)

        # Uniform 2x scaling scales adf_distances by 2, transfinite_weight_gradients by 1/2, spacetime_weights by 4 (2D area)
        uniform = affine_setup(source_hash=geom['source_hash'], scope='domain', regions=[], scale=[2.0, 2.0, 2.0])
        t_uni = transform_batches([batch], uniform)[0]
        self.assertEqual(t_uni['adf_status'], 'available')
        self.assertTrue(np.allclose(t_uni['adf_distances'], np.asarray(batch['adf_distances']) * 2.0))
        self.assertTrue(np.allclose(t_uni['transfinite_weight_gradients'], np.asarray(batch['transfinite_weight_gradients']) * 0.5))
        self.assertTrue(np.allclose(t_uni['spacetime_weights'], np.asarray(batch['spacetime_weights']) * 4.0))
        self.assertAlmostEqual(t_uni['spacetime_measure'], batch['spacetime_measure'] * 4.0, places=5)

        # Anisotropic scaling invalidates Euclidean ADFs cleanly
        aniso = affine_setup(source_hash=geom['source_hash'], scope='domain', regions=[], scale=[2.0, 1.0, 1.0])
        t_aniso = transform_batches([batch], aniso)[0]
        self.assertEqual(t_aniso['adf_status'], 'unavailable')
        self.assertNotIn('adf_distances', t_aniso)
        self.assertNotIn('transfinite_weights', t_aniso)

    def test_h8_geo_parameter_regex_block_comments_trailing_dot_and_arrays(self):
        with TemporaryDirectory() as tmp:
            geo = Path(tmp) / 'param_test.geo'
            geo.write_text(
                'r_in = 0.5; /* inline block comment */\n'
                'r_out = { 1., Min 0.1, Max 5.0 };\n'
                'edges = { 1, 2, 3, 4 };\n'
            )
            params = discover_geo_parameters(geo)
            names = [p['name'] for p in params]
            self.assertEqual(names, ['r_in', 'r_out'])
            updated = apply_geo_overrides_text(geo.read_text(), {'r_in': 0.75, 'r_out': 2.5})
            self.assertIn('r_in = 0.75; /* inline block comment */', updated)
            self.assertIn('r_out = { 2.5, Min 0.1, Max 5.0 };', updated)
            self.assertNotIn('2.5.', updated)
            self.assertIn('edges = { 1, 2, 3, 4 };', updated)

    def test_h11_h14_m1_m3_m7_units_unicode_netcdf_diffgeom_and_exact_tri_distance(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # H14: STEP file with CONVERSION_BASED_UNIT('INCH', ...) and base SI_UNIT reference
            step_in = root / 'inch_part.step'
            step_in.write_text(
                "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
                "#10 = ( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) );\n"
                "#11 = LENGTH_MEASURE_WITH_UNIT(LENGTH_MEASURE(25.4),#10);\n"
                "#12 = ( CONVERSION_BASED_UNIT('INCH',#11) LENGTH_UNIT() NAMED_UNIT(#13) );\n"
                "ENDSEC;\nEND-ISO-10303-21;\n"
            )
            self.assertEqual(detect_coordinate_units(step_in), 'in')

            # M1: Unicode labels in adf_region_labels and design parameter names export to NetCDF3 (.nc) cleanly
            geom = self.annulus
            regions = [
                {'label': 'Γ_inlet_α', 'entities': [[1, 1], [1, 2], [1, 3], [1, 4]]},
                {'label': 'Γ_outlet_β', 'entities': [[1, 5], [1, 6], [1, 7], [1, 8]]},
            ]
            req = _req(geom, 'unicode_adf', 'interior', [], count=12)
            batch = sample_geometry(req)
            batch = attach_adf_to_batch(batch, geom, regions=regions)
            nc_path = root / 'unicode.nc'
            export_samples([batch], nc_path)
            self.assertTrue(nc_path.is_file())

            # M3: 1D edge of 3D solid (no outward surface normal) gets unit orthogonal tangent_v
            box_geo = root / 'box3d.geo'
            box_geo.write_text('SetFactory("OpenCASCADE");\nBox(1) = {0, 0, 0, 1, 1, 1};\n')
            box_geom = load_geometry(box_geo)
            edge_req = _req(box_geom, 'box_edge', 'selection', [[1, 1]], count=12)
            edge_b = attach_differential_geometry(sample_geometry(edge_req))
            tu = np.asarray(edge_b['tangent_u'], dtype=np.float64)
            tv = np.asarray(edge_b['tangent_v'], dtype=np.float64)
            self.assertTrue(np.allclose(np.linalg.norm(tu, axis=1), 1.0, atol=1e-6))
            self.assertTrue(np.allclose(np.linalg.norm(tv, axis=1), 1.0, atol=1e-6))
            self.assertTrue(np.allclose(np.einsum('ij,ij->i', tu, tv), 0.0, atol=1e-6))

            # H11: Non-coplanar multi-face selection on 3D box does not attach single surface_plane_normal
            multi_face_req = _req(box_geom, 'two_faces', 'selection', [[2, 1], [2, 3]], count=16)
            multi_face_b = sample_geometry(multi_face_req)
            self.assertNotIn('surface_plane_normal', multi_face_b)

            # M7: Points sampled directly on a 2D face have exact 0.0 boundary distance to that same face
            face_req = _req(box_geom, 'face_dist', 'selection', [[2, 1]], count=16)
            face_req['refinement'] = {'entities': [[2, 1]], 'bias': 0.0, 'decay': 0.2, 'include_distance': True}
            face_b = sample_geometry(face_req)
            self.assertTrue(np.allclose(face_b['boundary_distances'], 0.0, atol=1e-10))

            # M6: mesh_convergence_report populates surface_bounds for 2D face targets
            conv = mesh_convergence_report(box_geom, target='selection', entities=[[2, 1]], resolutions=(16, 32), count=16)
            self.assertEqual(len(conv['surface_bounds']), 2)


if __name__ == '__main__':
    unittest.main()
