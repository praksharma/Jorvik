"""Sampling controls and isolated background generation."""
import json
import os
import sys
from .history import undoable
from PySide6.QtCore import QProcess, Qt
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QFormLayout, QComboBox,
    QSpinBox, QDoubleSpinBox, QLineEdit, QLabel, QPushButton, QHBoxLayout, QCheckBox, QMessageBox, QSlider, QScrollArea, QLayout)
from .sampling_methods import METHODS
from .recipe_ui import SamplingRecipeActions


class SamplingPanel(SamplingRecipeActions, QWidget):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.process = None
        self.cancelled = False
        self._recipe_busy = False
        self._pending_batch_list = None
        self.batches = []
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self.scroll.setWidget(content)
        outer.addWidget(self.scroll)
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.target = QComboBox()
        self.target.addItem('Selected faces / edges', 'selection')
        self.target.addItem('Domain interior', 'interior')
        form.addRow('Target', self.target)
        self.method = QComboBox()
        for key, label in METHODS.items():
            self.method.addItem(label, key)
        form.addRow('Method', self.method)
        self.count = QSpinBox()
        self.count.setRange(1, 50000)
        self.count.setValue(1000)
        self.count.setToolTip('Total points across the target entities. Regular grid uses a candidate budget and may return fewer points.')
        form.addRow('Points / grid budget', self.count)
        self.seed = QSpinBox()
        self.seed.setRange(0, 2147483647)
        self.seed.setValue(42)
        form.addRow('Seed', self.seed)
        self.label = QLineEdit('boundary')
        self.label.setToolTip('Each dataset has a unique label. After generation, the next available numbered label is filled in automatically.')
        form.addRow('Dataset label', self.label)
        self.resolution = QComboBox()
        for title, number in [('Standard', 32), ('Fine', 64)]:
            self.resolution.addItem(title, number)
        self.resolution.setToolTip('Independent sampling tessellation. Fine uses more memory and time; changing it changes the numerical domain approximation.')
        form.addRow('Geometry accuracy', self.resolution)
        available = min(64,len(os.sched_getaffinity(0)) if hasattr(os,'sched_getaffinity') else (os.cpu_count() or 1))
        self.compute_mode = QComboBox()
        self.compute_mode.addItem('Multicore','multicore')
        self.compute_mode.addItem('Reproducible','reproducible')
        self.compute_mode.setToolTip('Multicore speeds up geometry meshing. Reproducible uses one meshing thread and the source mesher for repeatable coordinates.')
        form.addRow('Compute mode',self.compute_mode)
        self.cpu_threads = QSpinBox()
        self.cpu_threads.setRange(1,available)
        self.cpu_threads.setValue(min(4,available))
        self.cpu_threads.setToolTip('Maximum CPU threads for geometry meshing. Some geometry queries and sampling stages remain serial.')
        form.addRow('CPU cores',self.cpu_threads)
        self.compute_mode.currentIndexChanged.connect(self.update_compute_mode)
        self.refinement_target = QComboBox()
        self.refinement_target.addItem('None', None)
        self.refinement_target.setToolTip('Optional reference boundary (saved region or imported 1D/2D group) for unsigned boundary distance d(x) and spatial refinement.')
        form.addRow('Distance / refinement', self.refinement_target)
        self.refinement_bias = QDoubleSpinBox()
        self.refinement_bias.setDecimals(2)
        self.refinement_bias.setRange(0.0, 10.0)
        self.refinement_bias.setSingleStep(0.5)
        self.refinement_bias.setValue(0.0)
        self.refinement_bias.setToolTip('Boundary refinement bias α ≥ 0. Set α = 0 to keep uniform spatial sampling while computing d(x).')
        form.addRow('Boundary bias', self.refinement_bias)
        self.refinement_decay = QDoubleSpinBox()
        self.refinement_decay.setDecimals(2)
        self.refinement_decay.setRange(0.01, 10.0)
        self.refinement_decay.setSingleStep(0.05)
        self.refinement_decay.setValue(0.15)
        self.refinement_decay.setToolTip('Decay scale σ / L relative to the domain bounding-box diagonal.')
        form.addRow('Decay scale', self.refinement_decay)
        self.include_distance = QCheckBox('Export boundary distance d(x)')
        self.include_distance.setChecked(True)
        form.addRow('', self.include_distance)
        self.periodic_target = QComboBox()
        self.periodic_target.addItem('None', None)
        self.periodic_target.setToolTip('Optional partner boundary region or 1D/2D group for pointwise-paired periodic twin sampling.')
        form.addRow('Periodic partner', self.periodic_target)
        self.refinement_target.currentIndexChanged.connect(self.update_refinement_state)
        self.update_refinement_state()

        # PINN geometric enrichments
        self.include_differential_geometry = QCheckBox('Darboux tangents & curvatures (H, K)')
        self.include_differential_geometry.setToolTip(
            'Evaluate right-handed orthonormal Darboux tangent frames (t₁, t₂, n) and exact CAD principal, mean and Gaussian curvatures on 1D/2D boundary datasets.'
        )
        form.addRow('PINN tensors', self.include_differential_geometry)
        self.include_adf = QCheckBox('Smooth R-function ADF & transfinite weights')
        self.include_adf.setToolTip(
            'Evaluate C¹-smooth Rvachev R-equivalence Approximate Distance Functions d̃(x), spatial gradients and transfinite blending weights across boundary regions.'
        )
        form.addRow('', self.include_adf)
        self.include_spacetime = QCheckBox('Space-time QMC [t₀, T] & causal windows')
        self.include_spacetime.setToolTip(
            'Attach scrambled low-discrepancy timestamps t ∈ [t₀, T], causal temporal window indices and space-time quadrature weights.'
        )
        form.addRow('', self.include_spacetime)
        st_row = QHBoxLayout()
        self.time_start = QDoubleSpinBox()
        self.time_start.setDecimals(2); self.time_start.setRange(-1e4, 1e4); self.time_start.setValue(0.0)
        self.time_start.setToolTip('Start time t₀')
        self.time_end = QDoubleSpinBox()
        self.time_end.setDecimals(2); self.time_end.setRange(-1e4, 1e4); self.time_end.setValue(1.0)
        self.time_end.setToolTip('End time T > t₀')
        self.causal_windows = QSpinBox()
        self.causal_windows.setRange(1, 256); self.causal_windows.setValue(8)
        self.causal_windows.setToolTip('Number of causal temporal windows M')
        st_row.addWidget(self.time_start); st_row.addWidget(self.time_end); st_row.addWidget(self.causal_windows)
        form.addRow('t₀ / T / Windows', st_row)
        self.include_spacetime.toggled.connect(self.update_spacetime_state)
        self.update_spacetime_state()

        layout.addLayout(form)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.note)
        row = QHBoxLayout()
        self.generate = QPushButton('Generate samples')
        self.generate.clicked.connect(self.start)
        self.cancel = QPushButton('Cancel')
        self.cancel.clicked.connect(self.stop)
        self.cancel.setEnabled(False)
        row.addWidget(self.generate);row.addWidget(self.cancel)
        layout.addLayout(row)
        self.batch_all_button = QPushButton('Sample all regions + interior')
        self.batch_all_button.setToolTip('Generate datasets for all defined boundary regions (or groups) and the domain interior in a single pass, reusing the prepared CAD mesh.')
        self.batch_all_button.setEnabled(False)
        self.batch_all_button.clicked.connect(self.start_batch_all)
        layout.addWidget(self.batch_all_button)
        recipes = QHBoxLayout()
        self.save_recipe_button = QPushButton('Save recipe…'); self.save_recipe_button.clicked.connect(self.save_sampling_recipe)
        self.load_recipe_button = QPushButton('Load recipe…'); self.load_recipe_button.clicked.connect(self.load_sampling_recipe)
        for button in (self.save_recipe_button, self.load_recipe_button):
            button.setEnabled(False); recipes.addWidget(button)
        layout.addLayout(recipes)
        self.show_points = QCheckBox('Show sample points')
        self.show_points.setChecked(True)
        self.show_points.toggled.connect(self.refresh_style)
        layout.addWidget(self.show_points)
        self.through = QCheckBox('Show points through geometry')
        self.through.setChecked(True)
        self.through.toggled.connect(self.refresh_style)
        layout.addWidget(self.through)
        size_row = QHBoxLayout()
        size_row.addWidget(QLabel('Point size'))
        self.point_size = QSlider(Qt.Orientation.Horizontal)
        self.point_size.setRange(3, 16)
        self.point_size.setValue(window.settings.value('sampling/point_size', 7, type=int))
        self.point_size.setAccessibleName('Sample point size')
        self.point_size.setToolTip('Marker diameter in screen pixels. Changes only the preview.')
        self.size_label = QLabel()
        self.size_label.setMinimumWidth(self.size_label.fontMetrics().horizontalAdvance('16 px'))
        size_row.addWidget(self.point_size, 1)
        size_row.addWidget(self.size_label)
        layout.addLayout(size_row)

        viz_form = QFormLayout()
        viz_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.color_by = QComboBox()
        for title, key in [
            ('Dataset colour', 'dataset'),
            ('Boundary distance d(x)', 'distance'),
            ('Quadrature weight w', 'weight'),
            ('R-function ADF d̃(x)', 'adf'),
            ('Mean curvature H', 'mean_curvature'),
            ('Gaussian curvature K', 'gaussian_curvature'),
            ('Space-time timestamp t', 'time'),
            ('CAD entity tag', 'tag'),
        ]:
            self.color_by.addItem(title, key)
        self.color_by.setToolTip('Color sample points by dataset colour or any evaluated geometric/PINN scalar field.')
        viz_form.addRow('Color points by', self.color_by)
        self.colormap = QComboBox()
        for title, key in [('Viridis', 'viridis'), ('Plasma', 'plasma'), ('Coolwarm', 'coolwarm')]:
            self.colormap.addItem(title, key)
        self.colormap.setToolTip('Scientific colormap used when coloring points by a scalar field.')
        viz_form.addRow('Colormap', self.colormap)
        self.vector_mode = QComboBox()
        for title, key in [
            ('Off', 'off'),
            ('Outward normals n', 'normals'),
            ('Darboux frame (n, t₁, t₂)', 'darboux'),
        ]:
            self.vector_mode.addItem(title, key)
        self.vector_mode.setToolTip('Overlay 3D outward normal arrows or full Darboux tangent-normal frames on boundary points.')
        viz_form.addRow('Vector arrows', self.vector_mode)
        glyph_row = QHBoxLayout()
        self.glyph_scale = QSlider(Qt.Orientation.Horizontal)
        self.glyph_scale.setRange(20, 250)
        self.glyph_scale.setValue(100)
        self.glyph_scale.setToolTip('3D vector arrow length scale (20% to 250%).')
        self.glyph_scale_label = QLabel('1.0×')
        glyph_row.addWidget(self.glyph_scale, 1)
        glyph_row.addWidget(self.glyph_scale_label)
        viz_form.addRow('Arrow scale', glyph_row)
        layout.addLayout(viz_form)

        self.point_size.valueChanged.connect(self.refresh_style)
        self.color_by.currentIndexChanged.connect(self.refresh_style)
        self.colormap.currentIndexChanged.connect(self.refresh_style)
        self.vector_mode.currentIndexChanged.connect(self.refresh_style)
        self.glyph_scale.valueChanged.connect(self.refresh_style)
        self.refresh_style()
        self.export = QPushButton('Export samples…')
        self.export.setEnabled(False)
        self.export.clicked.connect(self.window.export_samples)
        layout.addWidget(self.export)
        self.clear = QPushButton('Clear generated datasets')
        self.clear.clicked.connect(self.clear_batches)
        layout.addWidget(self.clear)
        self.summary = QLabel('Open geometry to begin.')
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        layout.addStretch()
        self.method.currentIndexChanged.connect(self.update_note)
        self.target.currentIndexChanged.connect(self.update_note)
        self.update_note()
        self.generate.setEnabled(False)

    def update_compute_mode(self):
        self.cpu_threads.setEnabled(self.process is None and self.compute_mode.currentData()=='multicore')

    def update_refinement_state(self):
        enabled = self.process is None and self.refinement_target.currentData() is not None
        for control in (self.refinement_bias, self.refinement_decay, self.include_distance):
            control.setEnabled(enabled)

    def update_spacetime_state(self):
        enabled = self.process is None and self.include_spacetime.isChecked()
        for control in (self.time_start, self.time_end, self.causal_windows):
            control.setEnabled(enabled)

    def update_note(self):
        text = 'Boundary coordinates follow the original curves/surfaces. Surface trim limits and 3D interiors use numerical geometry.'
        if self.method.currentData() == 'grid':
            text += '\nGrid clipping can reduce the point count; face grids are regular in surface parameters.'
        elif self.method.currentData() == 'sobol':
            text += '\nPrefer a power-of-two count for Sobol. Geometry mapping can alter sequence balance.'
        self.note.setText(text)

    def geometry_loaded(self):
        self.clear_batches()
        self.refresh_targets()
        self.generate.setEnabled(True)
        self.batch_all_button.setEnabled(True)
        self.summary.setText('Select a target and generate a dataset.')
        self.save_recipe_button.setEnabled(True); self.load_recipe_button.setEnabled(True)

    def refresh_targets(self):
        current = self.target.currentData()
        self.target.blockSignals(True)
        while self.target.count() > 2:
            self.target.removeItem(2)
        for group in (self.window.geometry['groups'] if self.window.geometry else []):
            if group['dimension'] in (1, 2, 3):
                kind = 'edges' if group['dimension'] == 1 else ('faces' if group['dimension'] == 2 else 'volumes')
                name = group['name'] or f"Group {group['tag']}"
                self.target.addItem(f'{name} ({kind})', {'dimension': group['dimension'], 'tags': group['entities']})
        if self.window.geometry and self.window.geometry.get('solid_count', 0) > 1:
            for entity in self.window.geometry.get('topology', []):
                if entity['dimension'] == 3:
                    self.target.addItem(f"Volume {entity['tag']}", {'volume_tag': entity['tag']})
            iface_faces = self.window.geometry.get('assembly', {}).get('shared_interface_faces', [])
            if iface_faces:
                self.target.addItem('Shared internal interfaces (paired ±n)', {'internal_interface': True, 'faces': list(iface_faces)})
        for region in self.window.boundary_regions:
            self.target.addItem('Region: ' + region['label'], {'region_id': region['id']})
        index = next((i for i in range(self.target.count()) if self.target.itemData(i) == current), 0)
        self.target.setCurrentIndex(index)
        self.target.blockSignals(False)

        ref_current = self.refinement_target.currentData()
        self.refinement_target.blockSignals(True)
        while self.refinement_target.count() > 1:
            self.refinement_target.removeItem(1)
        self.refinement_target.addItem('Auto-detect BC junctions & sharp corners', {'singularity': True})
        for group in (self.window.geometry['groups'] if self.window.geometry else []):
            if group['dimension'] in (1, 2):
                kind = 'edges' if group['dimension'] == 1 else 'faces'
                name = group['name'] or f"Group {group['tag']}"
                self.refinement_target.addItem(f'{name} ({kind})', {'dimension': group['dimension'], 'tags': group['entities']})
        for region in self.window.boundary_regions:
            self.refinement_target.addItem('Region: ' + region['label'], {'region_id': region['id']})
        ref_index = next((i for i in range(self.refinement_target.count()) if self.refinement_target.itemData(i) == ref_current), 0)
        self.refinement_target.setCurrentIndex(ref_index)
        self.refinement_target.blockSignals(False)
        self.update_refinement_state()

        per_current = self.periodic_target.currentData()
        self.periodic_target.blockSignals(True)
        while self.periodic_target.count() > 1:
            self.periodic_target.removeItem(1)
        for group in (self.window.geometry['groups'] if self.window.geometry else []):
            if group['dimension'] in (1, 2):
                kind = 'edges' if group['dimension'] == 1 else 'faces'
                name = group['name'] or f"Group {group['tag']}"
                self.periodic_target.addItem(f'{name} ({kind})', {'dimension': group['dimension'], 'tags': group['entities'], 'label': name})
        for region in self.window.boundary_regions:
            self.periodic_target.addItem('Region: ' + region['label'], {'region_id': region['id']})
        per_index = next((i for i in range(self.periodic_target.count()) if self.periodic_target.itemData(i) == per_current), 0)
        self.periodic_target.setCurrentIndex(per_index)
        self.periodic_target.blockSignals(False)

    def set_busy(self, busy):
        self._recipe_busy = bool(busy)
        for control in (self.target, self.method, self.count, self.seed, self.label, self.resolution,
                        self.compute_mode, self.cpu_threads, self.refinement_target, self.periodic_target,
                        self.include_differential_geometry, self.include_adf, self.include_spacetime):
            control.setEnabled(not busy)
        self.update_compute_mode()
        self.update_refinement_state()
        self.update_spacetime_state()
        self.clear.setEnabled(not busy)
        self.generate.setEnabled(not busy and self.window.geometry is not None)
        self.batch_all_button.setEnabled(not busy and self.window.geometry is not None)
        self.cancel.setEnabled(busy)
        self.save_recipe_button.setEnabled(not busy and self.window.geometry is not None)
        self.load_recipe_button.setEnabled(not busy and self.window.geometry is not None)
        self.window.open_action.setEnabled(not busy)
        self.export.setEnabled(not busy and bool(self.batches))
        self.window.export_action.setEnabled(not busy and bool(self.batches))
        self.window.refresh_project_actions()

    def next_available_label(self, label, extra_used=()):
        used = set(self.window.sampled_areas.areas) | set(extra_used)
        if label not in used:
            return label
        base, separator, suffix = label.rpartition('_')
        if separator and suffix.isascii() and suffix.isdecimal():
            number = int(suffix) + 1
        else:
            base, number = label, 1
        while f'{base}_{number}' in used:
            number += 1
        return f'{base}_{number}'

    def _attach_pinn_options(self, request):
        geometry = self.window.geometry
        if self.include_differential_geometry.isChecked() and request.get('target') != 'interior':
            request['include_differential_geometry'] = True
        if self.include_adf.isChecked():
            request['include_adf'] = True
            request['all_entities'] = [
                {'dimension': e['dimension'], 'tag': e['tag']}
                for e in geometry.get('entities', [])
            ]
            if self.window.boundary_regions:
                request['adf_regions'] = [
                    {'label': r['label'], 'entities': r['entities']}
                    for r in self.window.boundary_regions
                ]
        if self.include_spacetime.isChecked():
            t0 = float(self.time_start.value())
            t1 = float(self.time_end.value())
            if t1 <= t0:
                raise ValueError('Space-time sampling requires end time T > start time t₀.')
            request['spacetime'] = {
                'enabled': True,
                'time_bounds': [t0, t1],
                'causal_windows': int(self.causal_windows.value()),
            }
        return request

    def build_request(self):
        """Read controls without generating or changing labels/selection."""
        if self.window.geometry is None: raise ValueError('Open geometry before preparing a sampling recipe.')
        target = self.target.currentData()
        snapshot = None
        internal_iface = False
        if isinstance(target, dict) and 'region_id' in target:
            from .regions import region_snapshot
            snapshot = region_snapshot(self.window.boundary_regions, self.window.geometry, target['region_id'])
            entities, kind = snapshot['entities'], 'region'
        elif isinstance(target, dict) and target.get('internal_interface'):
            entities = [[2, int(t)] for t in target['faces']]
            kind = 'selection'
            internal_iface = True
        elif isinstance(target, dict) and 'volume_tag' in target:
            entities, kind = [[3, target['volume_tag']]], 'interior'
        elif isinstance(target, dict):
            entities = [[target['dimension'], t] for t in target['tags']]
            kind = 'group'
        else:
            entities = [] if target == 'interior' else [list(key) for key in sorted(self.window.selection)]
            kind = target
        if kind != 'interior' and not entities:
            raise ValueError('Select faces/edges, choose an imported group, or choose Domain interior.')
        label = self.label.text().strip()
        if not label:
            raise ValueError('Give this dataset a label before generating points.')
        geometry = self.window.geometry
        request = {key: geometry[key] for key in ('source', 'source_hash', 'document')}
        for key in ('source_format', 'import_options', 'coordinate_units', 'source_dependencies'):
            if key in geometry:
                request[key] = geometry[key]
        request.update(target=kind, entities=entities, method=self.method.currentData(),
                       count=self.count.value(), seed=self.seed.value(), label=label,
                       resolution=self.resolution.currentData(),compute_mode=self.compute_mode.currentData(),
                       cpu_threads=self.cpu_threads.value() if self.compute_mode.currentData()=='multicore' else 1)
        if snapshot is not None:
            request['boundary_region'] = snapshot
        if internal_iface:
            request['internal_interface'] = True
        ref_target = self.refinement_target.currentData()
        if isinstance(ref_target, dict):
            if ref_target.get('singularity'):
                request['singularity_refinement'] = {
                    'bias': float(self.refinement_bias.value()) if self.refinement_bias.value() > 0 else 5.0,
                    'decay': float(self.refinement_decay.value()),
                    'regions': [
                        {'label': r['label'], 'entities': r['entities']}
                        for r in self.window.boundary_regions
                    ],
                }
                request['all_entities'] = [
                    {'dimension': e['dimension'], 'tag': e['tag']}
                    for e in geometry.get('entities', [])
                ]
            else:
                if 'region_id' in ref_target:
                    from .regions import region_snapshot
                    ref_snap = region_snapshot(self.window.boundary_regions, self.window.geometry, ref_target['region_id'])
                    ref_entities = ref_snap['entities']
                else:
                    ref_entities = [[ref_target['dimension'], t] for t in ref_target['tags']]
                request['refinement'] = {
                    'entities': ref_entities,
                    'bias': float(self.refinement_bias.value()),
                    'decay': float(self.refinement_decay.value()),
                    'include_distance': bool(self.include_distance.isChecked()),
                }
        per_target = self.periodic_target.currentData()
        if isinstance(per_target, dict):
            if kind == 'interior':
                raise ValueError('Periodic partner sampling requires a boundary target (edges or faces), not Domain interior.')
            if 'region_id' in per_target:
                from .regions import region_snapshot
                per_snap = region_snapshot(self.window.boundary_regions, self.window.geometry, per_target['region_id'])
                per_entities = per_snap['entities']
                per_base_label = per_snap['label']
            else:
                per_entities = [[per_target['dimension'], t] for t in per_target['tags']]
                per_base_label = per_target.get('label', 'periodic_partner')
            request['periodic_partner'] = {
                'entities': per_entities,
                'target_label': self.next_available_label(per_base_label, [label]),
                'translation': 'auto',
            }
        self._attach_pinn_options(request)
        return request

    def start(self):
        if self.process or not self.window.geometry or self.window.import_process or self.window.saving_project or self.window.project_io is not None:
            return
        try: request = self.build_request()
        except ValueError as error:
            QMessageBox.information(self, 'Sampling settings', str(error)); return
        request['label'] = self.next_available_label(request['label'])
        if isinstance(request.get('periodic_partner'), dict):
            p_base = request['periodic_partner']['target_label']
            request['periodic_partner']['target_label'] = self.next_available_label(p_base, [request['label']])
        self.label.setText(request['label'])
        self.generate_request(request)

    def start_batch_all(self):
        """Sample all defined boundary regions (or groups) plus the domain interior in a single batch run."""
        if self.process or not self.window.geometry or self.window.import_process or self.window.saving_project or self.window.project_io is not None:
            return
        geometry = self.window.geometry
        requests = []
        used_labels = set()
        base_seed = int(self.seed.value())
        from .regions import region_snapshot
        try:
            for idx, reg in enumerate(self.window.boundary_regions):
                snap = region_snapshot(self.window.boundary_regions, geometry, reg['id'])
                lbl = self.next_available_label(reg['label'], used_labels)
                used_labels.add(lbl)
                req = {key: geometry[key] for key in ('source', 'source_hash', 'document')}
                for key in ('source_format', 'import_options', 'coordinate_units', 'source_dependencies'):
                    if key in geometry:
                        req[key] = geometry[key]
                req.update(
                    target='region', entities=snap['entities'], boundary_region=snap,
                    method=self.method.currentData(), count=self.count.value(),
                    seed=(base_seed + idx * 997) % 2147483647, label=lbl,
                    resolution=self.resolution.currentData(), compute_mode=self.compute_mode.currentData(),
                    cpu_threads=self.cpu_threads.value() if self.compute_mode.currentData() == 'multicore' else 1,
                )
                self._attach_pinn_options(req)
                requests.append(req)
            if not requests:
                for idx, grp in enumerate(geometry.get('groups', [])):
                    if grp['dimension'] in (1, 2):
                        raw_name = grp['name'] or f"group_{grp['tag']}"
                        lbl = self.next_available_label(raw_name, used_labels)
                        used_labels.add(lbl)
                        req = {key: geometry[key] for key in ('source', 'source_hash', 'document')}
                        for key in ('source_format', 'import_options', 'coordinate_units', 'source_dependencies'):
                            if key in geometry:
                                req[key] = geometry[key]
                        req.update(
                            target='group', entities=[[grp['dimension'], t] for t in grp['entities']],
                            method=self.method.currentData(), count=self.count.value(),
                            seed=(base_seed + idx * 997) % 2147483647, label=lbl,
                            resolution=self.resolution.currentData(), compute_mode=self.compute_mode.currentData(),
                            cpu_threads=self.cpu_threads.value() if self.compute_mode.currentData() == 'multicore' else 1,
                        )
                        self._attach_pinn_options(req)
                        requests.append(req)
            if geometry.get('interior_domain') in ('planar', 'solid'):
                lbl = self.next_available_label('interior', used_labels)
                used_labels.add(lbl)
                req = {key: geometry[key] for key in ('source', 'source_hash', 'document')}
                for key in ('source_format', 'import_options', 'coordinate_units', 'source_dependencies'):
                    if key in geometry:
                        req[key] = geometry[key]
                req.update(
                    target='interior', entities=[],
                    method=self.method.currentData(), count=self.count.value(),
                    seed=(base_seed + len(requests) * 997) % 2147483647, label=lbl,
                    resolution=self.resolution.currentData(), compute_mode=self.compute_mode.currentData(),
                    cpu_threads=self.cpu_threads.value() if self.compute_mode.currentData() == 'multicore' else 1,
                )
                self._attach_pinn_options(req)
                requests.append(req)
        except ValueError as error:
            QMessageBox.information(self, 'Batch sampling', str(error))
            return
        if not requests:
            QMessageBox.information(self, 'Batch sampling', 'Define boundary regions or open a closed domain first.')
            return
        self.generate_batch_requests(requests)

    def generate_batch_requests(self, requests):
        if self.process or self.window.import_process or self.window.saving_project or self.window.project_io is not None:
            return
        self.history_before_generation = self.window.edit_snapshot()
        process = QProcess(self)
        self.process = process
        self.cancelled = False
        self.replace_label = None
        self.pending_area = requests[0]
        self._pending_batch_list = list(requests)
        for req in requests:
            self.window.sampled_areas.set_area(req, 'Generating')
        self.set_busy(True)
        self.summary.setText(f'Batch generating {len(requests)} datasets…')
        self.window.statusBar().showMessage(f'Batch generating {len(requests)} datasets…')
        process.started.connect(lambda: self.write_request(process, requests))
        process.finished.connect(lambda code, status: self.finished(process, code))
        process.errorOccurred.connect(lambda error: self.finished(process, -1) if error == QProcess.ProcessError.FailedToStart else None)
        process.start(sys.executable, ['-m', 'jorvik.sampling'])

    def generate_request(self, request, replace_label=None):
        if self.process or self.window.import_process or self.window.saving_project or self.window.project_io is not None:
            return
        self.history_before_generation = self.window.edit_snapshot()
        process = QProcess(self)
        self.process = process
        self.cancelled = False
        self.replace_label = replace_label
        self.pending_area = request
        self._pending_batch_list = None
        if replace_label is None:
            self.window.sampled_areas.set_area(request, 'Generating')
        self.set_busy(True)
        self.summary.setText('Generating samples…')
        self.window.statusBar().showMessage('Generating samples…')
        process.started.connect(lambda: self.write_request(process, request))
        process.finished.connect(lambda code, status: self.finished(process, code))
        process.errorOccurred.connect(lambda error: self.finished(process, -1) if error == QProcess.ProcessError.FailedToStart else None)
        process.start(sys.executable, ['-m', 'jorvik.sampling'])

    def write_request(self, process, request):
        process.write(json.dumps(request).encode())
        process.closeWriteChannel()

    def finished(self, process, code):
        if self.process is not process:
            return
        self.process = None
        pending_list = self._pending_batch_list
        self._pending_batch_list = None
        self.set_busy(False)
        try:
            if self.cancelled:
                if pending_list is not None:
                    for req in pending_list:
                        self.window.sampled_areas.set_area(req, 'Not generated (cancelled)')
                elif self.replace_label is None:
                    self.window.sampled_areas.set_area(self.pending_area, 'Not generated (cancelled)')
                self.summary.setText('Generation cancelled. Existing datasets retained.')
                return
            if code:
                raise ValueError(bytes(process.readAllStandardError()).decode(errors='replace')[-2000:] or 'Sampling process could not start.')
            payload = json.loads(bytes(process.readAllStandardOutput()))
            if isinstance(payload, list):
                if not payload or any(b['document'] != self.window.geometry['document'] for b in payload):
                    raise ValueError('The geometry changed during batch generation.')
                for batch in payload:
                    self.batches.append(batch)
                    self.window.sampled_areas.set_area(batch)
                total_pts = sum(b['count'] for b in payload)
                labels_str = ', '.join(b['label'] for b in payload)
                self.label.setText(self.next_available_label(payload[-1]['label']))
                self.summary.setText(f"Batch generated {len(payload)} datasets ({total_pts} total points): {labels_str}")
                self.refresh_preview()
                self.window.statusBar().showMessage(f"Batch generated {len(payload)} datasets ({total_pts} points)")
                return
            batch = payload
            if batch['document'] != self.window.geometry['document']:
                raise ValueError('The geometry changed during generation.')
            if self.replace_label is not None:
                old = self.replace_label
                previous, _ = self.window.sampled_areas.areas[old]
                if previous.get('colour'):
                    batch['colour'] = previous['colour']
                index = next((i for i,b in enumerate(self.batches) if b['label']==old),None)
                if batch['label'] != old:
                    self.window.sampled_areas.rename_area(old,batch['label'])
                if index is None:
                    self.batches.append(batch)
                else:
                    self.batches[index] = batch
                self.window.sampled_areas.set_area(batch)
                if self.window.selected_area == old:
                    self.window.show_sampled_area(batch['label'])
                self.window.remap_parameter_label(old,batch['label'])
            else:
                self.batches.append(batch)
                self.window.sampled_areas.set_area(batch)
            self.label.setText(self.next_available_label(batch['label']))
            self.summary.setText(f"{batch['label']}: {batch['count']} points\n" + '\n'.join(batch['notes']))
            self.refresh_preview()
            self.window.statusBar().showMessage(f"Generated {batch['count']} points for {batch['label']}")
        except (ValueError, KeyError) as error:
            if pending_list is not None:
                for req in pending_list:
                    self.window.sampled_areas.set_area(req, 'Not generated (failed)')
            elif self.replace_label is None:
                self.window.sampled_areas.set_area(self.pending_area, 'Not generated (failed)')
            self.summary.setText('Generation failed. Existing datasets retained.')
            QMessageBox.warning(self, 'Sampling failed', str(error))
        finally:
            action_name = 'batch generate datasets' if pending_list is not None else ('regenerate dataset' if self.replace_label else 'generate dataset')
            self.window.record_edit(action_name, self.history_before_generation)
            process.deleteLater()

    def stop(self):
        if self.process:
            self.cancelled = True
            self.process.kill()

    def shutdown(self):
        if self.process:
            process = self.process
            self.process = None
            process.kill()
            process.waitForFinished(2000)

    @undoable('clear datasets')
    def clear_batches(self):
        self.window.parametrisation_setup = None
        self.batches.clear()
        self.window.clear_isolation()
        self.window.sampled_areas.clear_areas()
        self.refresh_preview()
        self.summary.setText('No generated datasets.')
        self.window.update_selection()

    def preview_style(self):
        return {
            'visible': self.show_points.isChecked(),
            'through': self.through.isChecked(),
            'size': self.point_size.value(),
            'hiddenLabels': self.window.sampled_areas.hidden_labels(),
            'isolatedLabel': self.window.isolated_label(),
            'colours': self.window.sampled_areas.colours(),
            'colorBy': self.color_by.currentData(),
            'colormap': self.colormap.currentData(),
            'vectorMode': self.vector_mode.currentData(),
            'glyphScale': round(self.glyph_scale.value() / 100.0, 2),
        }

    def refresh_style(self):
        self.size_label.setText(f'{self.point_size.value()} px')
        self.glyph_scale_label.setText(f'{self.glyph_scale.value() / 100.0:.1f}×')
        self.window.settings.setValue('sampling/point_size', self.point_size.value())
        self.window.view.set_sample_style(self.preview_style())

    def refresh_preview(self):
        self.export.setEnabled(bool(self.batches) and self.process is None)
        self.window.export_action.setEnabled(self.export.isEnabled())
        self.window.view.set_samples({'batches': self.batches, **self.preview_style()})
