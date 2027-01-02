import importlib.util
import json
import os
import shlex
import pathlib
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest import mock


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BUILD_PY = REPO_ROOT / 'recipes' / 'build.py'
VALIDATE_RECIPES_PY = REPO_ROOT / '.github' / 'scripts' / 'validate_recipes.py'
SPEC = importlib.util.spec_from_file_location('openrecon_build', BUILD_PY)
openrecon_build = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(openrecon_build)


def base_label(parameters):
    return {
        'general': {'name': {'en': 'test'}, 'id': 'test', 'version': '1.0.0', 'vendor': 'neurodesk'},
        'reconstruction': {},
        'parameters': parameters,
    }


def config_parameter(values=None, default='validconfig'):
    if values is None:
        values = [{'id': 'validconfig', 'name': {'en': 'validconfig'}}]
    return {
        'id': 'config',
        'label': {'en': 'config'},
        'type': 'choice',
        'values': values,
        'default': default,
    }


class OpenReconLabelValidationTests(unittest.TestCase):
    def assert_validation_error(self, label, expected_text):
        with self.assertRaisesRegex(ValueError, expected_text):
            openrecon_build.validate_openrecon_label_metadata(label)

    def test_uses_machine_id_when_display_name_is_not_safe_for_docker(self):
        label = base_label([config_parameter()])
        label['general']['name']['en'] = 'spinalcordtoolbox GPU'
        label['general']['id'] = 'spinalcordtoolboxgpu'

        self.assertEqual(
            openrecon_build.get_machine_package_name(label),
            'spinalcordtoolboxgpu',
        )
        self.assertEqual(
            openrecon_build.get_docker_image_name(label),
            'openrecon_neurodesk_spinalcordtoolboxgpu:v1.0.0',
        )

    def test_spinalcordtoolbox_variants_have_import_safe_names(self):
        for variant in ('gpu', 'lite'):
            with self.subTest(variant=variant):
                path = REPO_ROOT / 'recipes' / f'spinalcordtoolbox_{variant}' / 'OpenReconLabel.json'
                label = json.loads(path.read_text())
                label['general']['version'] = '7.3.4'
                expected_name = f'spinalcordtoolbox{variant}'
                self.assertEqual(openrecon_build.get_machine_package_name(label), expected_name)
                self.assertEqual(label['general']['id'], expected_name)
                self.assertEqual(
                    openrecon_build.get_docker_image_name(label),
                    f'openrecon_neurodesk_{expected_name}:v7.3.4',
                )

    def test_underscore_display_name_falls_back_to_import_safe_id(self):
        label = base_label([config_parameter()])
        label['general']['name']['en'] = 'spinalcordtoolbox_lite'
        label['general']['id'] = 'spinalcordtoolboxlite'
        self.assertEqual(openrecon_build.get_machine_package_name(label), 'spinalcordtoolboxlite')

    def test_metadata_rejects_underscores_in_package_name(self):
        label = base_label([config_parameter()])
        label['general']['name']['en'] = 'spinalcordtoolbox_gpu'
        label['general']['id'] = 'spinalcordtoolbox_gpu'
        self.assert_validation_error(label, 'underscores')

    def test_metadata_rejects_underscores_in_vendor(self):
        label = base_label([config_parameter()])
        label['general']['vendor'] = 'neuro_desk'
        self.assert_validation_error(label, 'vendor.*underscores')

    def test_rejects_unsafe_display_name_without_safe_machine_id(self):
        label = base_label([config_parameter()])
        label['general']['name']['en'] = 'display name'
        label['general']['id'] = 'unsafe id'

        with self.assertRaisesRegex(ValueError, 'Docker- and filename-safe general.id'):
            openrecon_build.get_machine_package_name(label)

    def test_accepts_choice_default_listed_in_values(self):
        label = base_label(
            [
                config_parameter(),
                {
                    'id': 'metricsregion',
                    'label': {'en': 'Metrics Region'},
                    'type': 'choice',
                    'values': [
                        {'id': 'wholebody', 'name': {'en': 'wholebody'}},
                        {'id': 'abdomen', 'name': {'en': 'abdomen'}},
                        {'id': 'pelvis', 'name': {'en': 'pelvis'}},
                        {'id': 'thigh', 'name': {'en': 'thigh'}},
                        {'id': 'leg', 'name': {'en': 'leg'}},
                    ],
                    'default': 'wholebody',
                },
            ]
        )

        openrecon_build.validate_openrecon_label_metadata(label)

    def test_rejects_empty_choice_default(self):
        label = base_label(
            [
                config_parameter(),
                {
                    'id': 'metricsregion',
                    'label': {'en': 'Metrics Region'},
                    'type': 'choice',
                    'values': [{'id': 'wholebody', 'name': {'en': 'wholebody'}}],
                    'default': '',
                },
            ]
        )

        self.assert_validation_error(label, 'empty default')

    def test_rejects_choice_default_not_in_values(self):
        label = base_label(
            [
                config_parameter(),
                {
                    'id': 'metricsregion',
                    'label': {'en': 'Metrics Region'},
                    'type': 'choice',
                    'values': [{'id': 'wholebody', 'name': {'en': 'wholebody'}}],
                    'default': 'leg',
                },
            ]
        )

        self.assert_validation_error(label, 'not listed in values')

    def test_rejects_missing_config_parameter(self):
        label = base_label(
            [
                {
                    'id': 'metricsregion',
                    'label': {'en': 'Metrics Region'},
                    'type': 'choice',
                    'values': [{'id': 'wholebody', 'name': {'en': 'wholebody'}}],
                    'default': 'wholebody',
                },
            ]
        )

        self.assert_validation_error(label, 'exactly one parameter with id "config"; found 0')

    def test_ci_validation_rejects_missing_config_parameter(self):
        source_path = REPO_ROOT / 'recipes' / 'b0map' / 'OpenReconLabel.json'
        label = json.loads(source_path.read_text())
        label['parameters'] = [
            parameter
            for parameter in label['parameters']
            if parameter.get('id') != 'config'
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            label_path = pathlib.Path(tmpdir) / 'OpenReconLabel.json'
            label_path.write_text(json.dumps(label))
            (pathlib.Path(tmpdir) / 'params.sh').write_text('export version=1.0.0\n')
            result = subprocess.run(
                [sys.executable, str(VALIDATE_RECIPES_PY), str(label_path)],
                capture_output=True,
                text=True,
            )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('exactly one parameter with id "config"', result.stdout)

    def test_rejects_duplicate_config_parameter(self):
        label = base_label([config_parameter(), config_parameter(default='other')])

        self.assert_validation_error(label, 'exactly one parameter with id "config"; found 2')

    def test_rejects_malformed_config_parameter(self):
        label = base_label(
            [
                {
                    'id': 'config',
                    'label': {'en': 'config'},
                    'type': 'string',
                    'default': 'validconfig',
                },
            ]
        )

        self.assert_validation_error(label, 'parameter "config" must have type "choice"')

    def test_rejects_duplicate_parameter_ids_and_choice_value_ids(self):
        label = base_label(
            [
                config_parameter(
                    values=[
                        {'id': 'validconfig', 'name': {'en': 'validconfig'}},
                        {'id': 'validconfig', 'name': {'en': 'validconfig duplicate'}},
                    ]
                ),
                {
                    'id': 'sendoriginal',
                    'label': {'en': 'Send original'},
                    'type': 'boolean',
                    'default': True,
                },
                {
                    'id': 'sendoriginal',
                    'label': {'en': 'Send original again'},
                    'type': 'boolean',
                    'default': False,
                },
            ]
        )

        self.assert_validation_error(label, 'duplicate')

    def test_creates_fire_config_json_from_openrecon_label_defaults(self):
        label = base_label(
            [
                config_parameter(values=[{'id': 'vesselboost', 'name': {'en': 'vesselboost'}}]),
                {'id': 'sendoriginal', 'type': 'boolean', 'default': True},
                {'id': 'vbuseblending', 'type': 'boolean', 'default': False},
                {'id': 'vboverlap', 'type': 'int', 'default': 50},
                {'id': 'runtimeonly', 'type': 'string'},
            ]
        )

        config = json.loads(openrecon_build.create_fire_config_json_text(label, 'vesselboost'))

        self.assertEqual(
            config,
            {
                'version': '1.1.0',
                'parameters': {
                    'config': 'vesselboost',
                    'sendoriginal': True,
                    'vbuseblending': False,
                    'vboverlap': 50,
                },
            },
        )

    def test_writes_fire_config_json_files_and_allows_recipe_overrides(self):
        label = base_label(
            [
                config_parameter(
                    values=[
                        {'id': 'generated', 'name': {'en': 'generated'}},
                        {'id': 'override', 'name': {'en': 'override'}},
                    ],
                    default='generated',
                ),
                {'id': 'sendoriginal', 'type': 'boolean', 'default': True},
            ]
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = pathlib.Path(tmpdir)
            stage_dir = tmpdir / 'stage'
            recipe_dir = tmpdir / 'recipe'
            stage_dir.mkdir()
            recipe_dir.mkdir()
            override = {'version': '1.1.0', 'parameters': {'config': 'override', 'sendoriginal': False}}
            (recipe_dir / 'wip_070_fire_override.json').write_text(json.dumps(override))

            written = openrecon_build.write_fire_config_json_files(stage_dir, recipe_dir, label)

            self.assertIn('fire/config/wip_070_fire_generated.json', written)
            self.assertIn('fire/config/wip_070_fire_override.json', written)
            generated_path = stage_dir / 'fire' / 'config' / 'wip_070_fire_generated.json'
            override_path = stage_dir / 'fire' / 'config' / 'wip_070_fire_override.json'
            self.assertEqual(json.loads(generated_path.read_text())['parameters']['sendoriginal'], True)
            self.assertEqual(json.loads(override_path.read_text()), override)

    def test_fire_ini_name_and_install_text_are_direct_copy_ready(self):
        ini_name = openrecon_build.get_fire_ini_filename('openreconi2iexample')
        install_text = openrecon_build.create_fire_install_text('FIRE_neurodesk_openreconi2iexample_V1.0.57.img', ini_name)

        self.assertEqual(ini_name, 'wip_070_fire_openreconi2iexample.ini')
        self.assertIn('Included scanner-copy paths', install_text)
        self.assertIn('MriCustomer\\Ice', install_text)
        self.assertIn('Ice\\wip_070_fire_*.ipr', install_text)
        self.assertIn('Ice\\fire\\chroot\\FIRE_neurodesk_openreconi2iexample_V1.0.57.img', install_text)
        self.assertIn('Ice\\fire\\wip_070_fire_openreconi2iexample.ini', install_text)
        self.assertIn('Ice\\fire\\share\\code', install_text)
        self.assertIn('README.md', install_text)
        self.assertNotIn('fire.ini.template', install_text)
        self.assertNotIn('IceFireImageAddin', install_text)
        self.assertNotIn('Typical scanner-side locations', install_text)

    def test_fire_ini_template_includes_openrecon_connection_section(self):
        ini_text = openrecon_build.create_fire_ini_template(
            'FIRE_neurodesk_openreconi2iexample_V1.0.70.img',
            '/usr/local/bin/start-fire-openrecon.sh',
            'python3',
        )

        self.assertIn('[OpenRecon]', ini_text)
        self.assertIn('hostname=192.168.2.2', ini_text)
        self.assertIn('port=9002', ini_text)
        self.assertIn('[chroot]', ini_text)
        self.assertLess(ini_text.index('[OpenRecon]'), ini_text.index('[chroot]'))

    def test_fire_bundle_stage_puts_scanner_files_under_ice(self):
        label = base_label(
            [
                config_parameter(values=[{'id': 'openreconi2iexample', 'name': {'en': 'openreconi2iexample'}}]),
                {'id': 'sendoriginal', 'type': 'boolean', 'default': False},
            ]
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = pathlib.Path(tmpdir)
            stage_dir = tmpdir / 'stage'
            recipe_dir = tmpdir / 'recipe'
            stage_dir.mkdir()
            recipe_dir.mkdir()
            (recipe_dir / 'wip_070_fire_IceFireImageAddin_VesselBoost.ipr').write_text('wrong package')
            (recipe_dir / 'wip_070_fire_IceFireImageAddin_VesselBoost.xml').write_text('wrong package')
            (recipe_dir / 'README.md').write_text('# openreconi2iexample\n')
            fire_img = tmpdir / 'FIRE_neurodesk_openreconi2iexample_V1.0.57.img'
            docs = tmpdir / 'OpenRecon_neurodesk_openreconi2iexample_V1.0.57.pdf'
            fire_img.write_text('img')
            docs.write_text('pdf')
            ini_name = openrecon_build.get_fire_ini_filename('openreconi2iexample')

            openrecon_build.build_fire_bundle_stage(
                stage_dir=stage_dir,
                fire_img_path=fire_img,
                fire_ini_name=ini_name,
                fire_ini_text='[chroot]\n',
                install_text='install\n',
                docs_source_path=docs,
                json_data=label,
                package_name='openreconi2iexample',
                recipe_dir=recipe_dir,
            )

            ice_dir = stage_dir / 'Ice'
            self.assertTrue((ice_dir / 'wip_070_fire_openreconi2iexample.ipr').is_file())
            self.assertTrue((ice_dir / 'wip_070_fire_openreconi2iexample.xml').is_file())
            self.assertTrue((ice_dir / 'fire' / 'chroot' / fire_img.name).is_file())
            self.assertTrue((ice_dir / 'fire' / ini_name).is_file())
            self.assertTrue((ice_dir / 'fire' / 'config' / 'wip_070_fire_openreconi2iexample.json').is_file())
            self.assertTrue((ice_dir / 'fire' / 'share' / 'code' / 'PLACEHOLDER.txt').is_file())
            self.assertTrue((stage_dir / 'INSTALL_FIRE.txt').is_file())
            self.assertTrue((stage_dir / 'README.md').is_file())
            self.assertTrue((stage_dir / docs.name).is_file())
            self.assertFalse((stage_dir / 'fire').exists())
            self.assertFalse((stage_dir / fire_img.name).exists())
            self.assertFalse((stage_dir / 'share').exists())
            self.assertFalse((stage_dir / 'wip_070_fire_IceFireImageAddin_VesselBoost.ipr').exists())
            self.assertFalse((stage_dir / 'wip_070_fire_IceFireImageAddin_VesselBoost.xml').exists())
            self.assertFalse((ice_dir / 'wip_070_fire_IceFireImageAddin_openreconi2iexample.ipr').exists())
            self.assertFalse((ice_dir / 'wip_070_fire_IceFireImageAddin_openreconi2iexample.xml').exists())

    def test_generated_fire_workflow_loads_bundled_default_config(self):
        for config_ids in [('primary',), ('alternative', 'primary')]:
            with self.subTest(config_ids=config_ids), tempfile.TemporaryDirectory() as tmpdir:
                label = base_label([
                    config_parameter(
                        values=[{'id': value, 'name': {'en': value}} for value in config_ids],
                        default='primary',
                    ),
                    {'id': 'incomingB0phase', 'type': 'choice', 'default': 'siemens'},
                    {'id': 'sendoriginal', 'type': 'boolean', 'default': False},
                ])
                tmpdir = pathlib.Path(tmpdir)
                recipe_dir = tmpdir / 'recipe'
                recipe_dir.mkdir()
                stage_dir = tmpdir / 'stage'
                fire_img = tmpdir / 'test.img'
                docs = tmpdir / 'test.pdf'
                fire_img.write_text('img')
                docs.write_text('pdf')

                openrecon_build.build_fire_bundle_stage(
                    stage_dir=stage_dir,
                    fire_img_path=fire_img,
                    fire_ini_name=openrecon_build.get_fire_ini_filename('test'),
                    fire_ini_text='[chroot]\n',
                    install_text='install\n',
                    docs_source_path=docs,
                    json_data=label,
                    package_name='test',
                    recipe_dir=recipe_dir,
                )

                ice_dir = stage_dir / 'Ice'
                workflow = ET.parse(ice_dir / 'wip_070_fire_test.xml')
                marshal = workflow.getroot().find('{OpenRecon}Marshal')
                self.assertEqual(marshal.findtext('{OpenRecon}Config'), 'primary')
                config_reference = marshal.findtext('{OpenRecon}JsonConfig')
                reference_parts = pathlib.PureWindowsPath(config_reference).parts
                self.assertTrue(reference_parts, 'Generated workflow must load its bundled JSON settings')
                self.assertEqual(reference_parts[0], '%CustomerIceProgs%')
                config_path = ice_dir.joinpath(*reference_parts[1:])
                config = json.loads(config_path.read_text())
                self.assertEqual(config['parameters'], {
                    'config': 'primary',
                    'incomingB0phase': 'siemens',
                    'sendoriginal': False,
                })
                for config_id in config_ids:
                    bundled_config = json.loads(
                        (ice_dir / 'fire' / 'config' / f'wip_070_fire_{config_id}.json').read_text()
                    )
                    self.assertEqual(bundled_config['parameters']['config'], config_id)

    def test_fire_bundle_stage_uses_exact_recipe_workflow_file_overrides(self):
        label = base_label(
            [
                config_parameter(values=[{'id': 'sodiumnufft', 'name': {'en': 'sodiumnufft'}}]),
            ]
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = pathlib.Path(tmpdir)
            stage_dir = tmpdir / 'stage'
            recipe_dir = tmpdir / 'recipe'
            stage_dir.mkdir()
            recipe_dir.mkdir()
            (recipe_dir / 'wip_070_fire_sodiumnufft.xml').write_text('<custom-workflow />\n')
            (recipe_dir / 'wip_070_fire_sodiumnufft.ipr').write_text('<custom-ipr />\n')
            fire_img = tmpdir / 'FIRE_neurodesk_sodiumnufft_V0.1.4.img'
            docs = tmpdir / 'OpenRecon_neurodesk_sodiumnufft_V0.1.4.pdf'
            fire_img.write_text('img')
            docs.write_text('pdf')

            openrecon_build.build_fire_bundle_stage(
                stage_dir=stage_dir,
                fire_img_path=fire_img,
                fire_ini_name=openrecon_build.get_fire_ini_filename('sodiumnufft'),
                fire_ini_text='[chroot]\n',
                install_text='install\n',
                docs_source_path=docs,
                json_data=label,
                package_name='sodiumnufft',
                recipe_dir=recipe_dir,
            )

            ice_dir = stage_dir / 'Ice'
            self.assertEqual((ice_dir / 'wip_070_fire_sodiumnufft.xml').read_text(), '<custom-workflow />\n')
            self.assertEqual((ice_dir / 'wip_070_fire_sodiumnufft.ipr').read_text(), '<custom-ipr />\n')
            self.assertTrue((ice_dir / 'fire' / 'config' / 'wip_070_fire_sodiumnufft.json').is_file())

    def test_qsmxt_fire_bundle_uses_fork_safe_workflow_and_matching_config(self):
        recipe_dir = REPO_ROOT / 'recipes' / 'qsmxt'
        label = json.loads((recipe_dir / 'OpenReconLabel.json').read_text())

        expected_defaults = {
            'config': 'qsmxt',
            'inputseries': 'distortion-corrected',
            'sendoutputs': 'qsm',
            'inhomogeneitycorrection': 'standard',
            'maskpreset': 'hd-bet',
            'pipelinepreset': 'custom',
            'unwrappingalgorithm': 'romeo',
            'bfalgorithm': 'vsharp',
            'qsmalgorithm': 'rts',
            'vsharpgrid': 'native',
            'twopass': False,
            'qsmreference': 'mean',
            'sourceseparation': 'off',
            'regionalqsmtable': False,
        }
        config_ids = ('qsmxt', 'qsmxt_gre_motion', 'qsmxt_ep3d', 'qsmxt_ep3d_denoise')
        parameters = {parameter['id']: parameter for parameter in label['parameters']}
        self.assertEqual(
            [parameter['id'] for parameter in label['parameters']],
            list(expected_defaults),
        )
        self.assertEqual([value['id'] for value in parameters['config']['values']], list(config_ids))
        self.assertEqual(
            [value['id'] for value in parameters['pipelinepreset']['values']],
            [
                'custom', 'romeo-resharp-rts', 'romeo-ismv-hdqsm',
                'romeo-resharp-tikhonov', 'romeo-resharp-tv', 'romeo-resharp-hdqsm',
                'romeo-ismv-rts', 'romeo-ismv-whqsm', 'romeo-sharp-whqsm',
                'romeo-resharp-whqsm', 'romeo-sharp-tikhonov', 'qsmart', 'tgv',
                'autoqsm', 'nextqsm', 'iqsm', 'iqsm-plus',
            ],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = pathlib.Path(tmpdir)
            stage_dir = tmpdir / 'stage'
            stage_dir.mkdir()
            fire_img = tmpdir / f'FIRE_neurodesk_qsmxt_V{label["general"]["version"]}.img'
            docs = tmpdir / f'OpenRecon_neurodesk_qsmxt_V{label["general"]["version"]}.pdf'
            fire_img.write_text('img')
            docs.write_text('pdf')

            openrecon_build.build_fire_bundle_stage(
                stage_dir=stage_dir,
                fire_img_path=fire_img,
                fire_ini_name=openrecon_build.get_fire_ini_filename('qsmxt'),
                fire_ini_text='[OpenRecon]\nport=9002\n',
                install_text='install\n',
                docs_source_path=docs,
                json_data=label,
                package_name='qsmxt',
                recipe_dir=recipe_dir,
            )

            ice_dir = stage_dir / 'Ice'
            workflow_xml = (ice_dir / 'wip_070_fire_qsmxt.xml').read_text()
            config = json.loads(
                (ice_dir / 'fire' / 'config' / 'wip_070_fire_qsmxt.json').read_text()
            )

            self.assertTrue((ice_dir / 'wip_070_fire_qsmxt.ipr').is_file())
            self.assertTrue((ice_dir / 'fire' / 'wip_070_fire_qsmxt.ini').is_file())
            self.assertIn('<Config>qsmxt</Config>', workflow_xml)
            self.assertIn(
                '<JsonConfig>%CustomerIceProgs%\\fire\\config\\wip_070_fire_qsmxt.json</JsonConfig>',
                workflow_xml,
            )
            self.assertNotIn('invertcontrast', workflow_xml)
            self.assertIn('<ImageEmitter>\n    <Anchor>imafinish</Anchor>', workflow_xml)
            self.assertIn('<Injector>\n    <Anchor>MiniHeadFillDecorator</Anchor>', workflow_xml)
            self.assertIn('<AutoConfigure></AutoConfigure>', workflow_xml)
            self.assertNotIn('<AutoConfigure>image2image</AutoConfigure>', workflow_xml)
            self.assertEqual(config['parameters']['config'], 'qsmxt')
            self.assertEqual(config['parameters'], expected_defaults)
            self.assertEqual(config['parameters']['qsmalgorithm'], 'rts')
            for config_id in config_ids:
                with self.subTest(config_id=config_id):
                    generated = json.loads(
                        (ice_dir / 'fire' / 'config' / f'wip_070_fire_{config_id}.json').read_text()
                    )['parameters']
                    self.assertEqual(generated, dict(expected_defaults, config=config_id))
                    self.assertIs(generated['twopass'], False)
                    self.assertIs(generated['regionalqsmtable'], False)
                    self.assertNotIn('motioncorrection', generated)
            self.assertNotEqual(set(config['parameters']), {'options', 'sendOriginal'})

    def test_removes_platform_metadata_files_from_fire_bundle_output(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bundle_dir = pathlib.Path(tmpdir) / 'bundle'
            nested_dir = bundle_dir / 'fire'
            nested_dir.mkdir(parents=True)
            (bundle_dir / '._INSTALL_FIRE.txt').write_text('metadata')
            (bundle_dir / '.DS_Store').write_text('metadata')
            (nested_dir / '._config').write_text('metadata')
            (nested_dir / 'wip_070_fire_test.ini').write_text('[chroot]\n')

            openrecon_build.remove_platform_metadata_files(bundle_dir)

            self.assertFalse((bundle_dir / '._INSTALL_FIRE.txt').exists())
            self.assertFalse((bundle_dir / '.DS_Store').exists())
            self.assertFalse((nested_dir / '._config').exists())
            self.assertTrue((nested_dir / 'wip_070_fire_test.ini').exists())

    def test_config_module_validation_script_checks_importable_process_modules(self):
        script = openrecon_build.create_config_module_validation_script('OpenRecon_test:V1.0.0', ['musclemap'])

        self.assertIn('docker run --rm --platform linux/amd64', script)
        self.assertIn('/opt/code/python-ismrmrd-server', script)
        self.assertIn('importlib.util.find_spec', script)
        self.assertIn('callable(process)', script)
        self.assertIn('direct_validation_log=/tmp/openrecon_config_direct_validation.log', script)
        self.assertIn('>"${direct_validation_log}" 2>&1', script)
        self.assertIn('resolve_openrecon_python()', script)
        self.assertIn('python3 python python3.11', script)
        self.assertIn("can_import_openrecon_python_requirements", script)
        self.assertIn('"import ismrmrd"', script)
        self.assertIn('"$OPENRECON_PYTHON" - "$@"', script)
        self.assertIn('Nested validation container could not start', script)
        self.assertIn('docker cp "${tmp_container}:/." "${validation_root}"', script)
        self.assertIn('create_chroot_device urandom 1 9', script)
        self.assertIn('mknod -m 666 "${device_path}"', script)
        self.assertIn('openrecon_config_validation_env.sh', script)
        self.assertIn('chroot "${validation_root}"', script)
        self.assertIn('Direct container validation output:', script)
        self.assertIn('exit "$fallback_status"', script)
        self.assertIn('musclemap', script)

    def test_config_module_validation_script_skips_nested_container_on_arm64(self):
        script = openrecon_build.create_config_module_validation_script(
            'OpenRecon_test:V1.0.0',
            ['musclemap'],
            run_direct_validation=False,
        )

        self.assertIn('run_direct_config_validation=0', script)
        self.assertIn(
            'Compatibility mode: using copied-rootfs validation',
            script,
        )
        self.assertIn('docker cp "${tmp_container}:/." "${validation_root}"', script)

    def test_direct_config_validation_is_only_preferred_on_amd64_hosts(self):
        with mock.patch.object(openrecon_build.platform, 'machine', return_value='arm64'):
            self.assertFalse(openrecon_build.should_run_direct_config_validation())

        with mock.patch.object(openrecon_build.platform, 'machine', return_value='x86_64'):
            self.assertTrue(openrecon_build.should_run_direct_config_validation())

    def test_fire_rootfs_creates_required_device_nodes_before_validation(self):
        with (
            mock.patch.object(openrecon_build, 'ensure_dind_image_available'),
            mock.patch.object(openrecon_build, 'run_dind_build_process') as run_dind_mock,
            mock.patch.object(openrecon_build.subprocess, 'check_output'),
            mock.patch.object(openrecon_build.subprocess, 'run'),
        ):
            openrecon_build.build_artifacts_in_dind(
                docker_image_name='openrecon_test:v1.0.0',
                dockerfile_path='OpenRecon.dockerfile',
                openrecon_tar_name='OpenRecon_test.tar',
                fire_img_name='FIRE_test.img',
                fire_rootfs_tar_name='FIRE_test.rootfs.tar',
                create_openrecon_package=False,
                create_fire_package=True,
                use_local_image=False,
                base_docker_image='base:test',
                force_local_only=False,
                keep_cache=False,
                fire_free_space_mb=50,
                fire_server_command=openrecon_build.get_fire_server_command(),
                startup_script_path='/usr/local/bin/start-fire-openrecon.sh',
                validate_default_runtime=True,
                config_module_names=['test'],
            )

        docker_build_script = run_dind_mock.call_args.args[0][-1]
        fire_device_path = 'device_path="${mount_dir}/dev/${device_name}"'
        fire_validation = 'echo "🔍 Validating FIRE chroot contents..."'

        self.assertIn('mkdir -p "${mount_dir}/dev"', docker_build_script)
        self.assertIn(fire_device_path, docker_build_script)
        self.assertIn('create_chroot_device null 1 3', docker_build_script)
        self.assertIn('create_chroot_device zero 1 5', docker_build_script)
        self.assertIn('create_chroot_device random 1 8', docker_build_script)
        self.assertIn('create_chroot_device urandom 1 9', docker_build_script)
        self.assertLess(docker_build_script.index(fire_device_path), docker_build_script.index(fire_validation))

    def test_dind_daemon_binds_only_unix_socket(self):
        with (
            mock.patch.object(openrecon_build, 'ensure_dind_image_available'),
            mock.patch.object(openrecon_build, 'run_dind_build_process') as run_dind_mock,
            mock.patch.object(openrecon_build.subprocess, 'check_output'),
            mock.patch.object(openrecon_build.subprocess, 'run'),
        ):
            openrecon_build.build_artifacts_in_dind(
                docker_image_name='openrecon_test:v1.0.0',
                dockerfile_path='OpenRecon.dockerfile',
                openrecon_tar_name='OpenRecon_test.tar',
                fire_img_name='FIRE_test.img',
                fire_rootfs_tar_name='FIRE_test.rootfs.tar',
                create_openrecon_package=True,
                create_fire_package=False,
                use_local_image=False,
                base_docker_image='base:test',
                force_local_only=False,
                keep_cache=False,
                fire_free_space_mb=50,
                fire_server_command=openrecon_build.get_fire_server_command(),
                startup_script_path='/usr/local/bin/start-fire-openrecon.sh',
                validate_default_runtime=False,
                config_module_names=['test'],
            )

        dind_run_args = run_dind_mock.call_args.args[0]
        docker_build_script = dind_run_args[-1]
        self.assertIn('docker:24.0-dind', dind_run_args)
        self.assertIn('dockerd --host=unix:///var/run/docker.sock &', docker_build_script)
        self.assertNotIn('tcp://0.0.0.0:2375', docker_build_script)

    def test_retries_transient_dind_wrapper_start_failure(self):
        class FakeStdout:
            def __init__(self, lines):
                self.lines = iter(lines)

            def __iter__(self):
                return self

            def __next__(self):
                return next(self.lines)

            def close(self):
                pass

        class FakeProcess:
            def __init__(self, lines, returncode):
                self.stdout = FakeStdout(lines)
                self.returncode = returncode

            def wait(self):
                return self.returncode

        failing_lines = [
            'docker: Error response from daemon: failed to create task for container: '
            'failed to create shim task: OCI runtime create failed: runc create failed: '
            'unable to start container process: waiting for init preliminary setup: '
            'read init-p: connection reset by peer: unknown.\n',
        ]
        successful_lines = ['✓ Docker daemon is ready\n']
        processes = [
            FakeProcess(failing_lines, 125),
            FakeProcess(successful_lines, 0),
        ]

        with mock.patch.object(openrecon_build.subprocess, 'Popen', side_effect=processes) as popen_mock:
            output = openrecon_build.run_dind_build_process(
                ['docker', 'run', '--rm', 'docker:24.0-dind'],
                max_attempts=2,
                retry_delay_seconds=0,
            )

        self.assertEqual(popen_mock.call_count, 2)
        self.assertIn('✓ Docker daemon is ready', output)

    def test_does_not_retry_non_transient_dind_build_failure(self):
        class FakeStdout:
            def __iter__(self):
                return iter(['The command failed for a recipe-specific reason\n'])

            def close(self):
                pass

        class FakeProcess:
            stdout = FakeStdout()
            returncode = 1

            def wait(self):
                return self.returncode

        with mock.patch.object(openrecon_build.subprocess, 'Popen', return_value=FakeProcess()) as popen_mock:
            with self.assertRaises(subprocess.CalledProcessError):
                openrecon_build.run_dind_build_process(
                    ['docker', 'run', '--rm', 'docker:24.0-dind'],
                    max_attempts=2,
                    retry_delay_seconds=0,
                )

        self.assertEqual(popen_mock.call_count, 1)

    def test_does_not_retry_inner_validation_container_start_failure(self):
        class FakeStdout:
            def __iter__(self):
                return iter([
                    '🚀 Starting Docker daemon...\n',
                    '✓ Docker daemon is ready\n',
                    '🔍 Validating OpenRecon config modules inside image...\n',
                    'docker: Error response from daemon: failed to create task for container: '
                    'failed to create shim task: OCI runtime create failed: runc create failed: '
                    'unable to start container process: waiting for init preliminary setup: '
                    'read init-p: connection reset by peer: unknown.\n',
                ])

            def close(self):
                pass

        class FakeProcess:
            stdout = FakeStdout()
            returncode = 1

            def wait(self):
                return self.returncode

        with mock.patch.object(openrecon_build.subprocess, 'Popen', return_value=FakeProcess()) as popen_mock:
            with self.assertRaises(subprocess.CalledProcessError):
                openrecon_build.run_dind_build_process(
                    ['docker', 'run', '--rm', 'docker:24.0-dind'],
                    max_attempts=2,
                    retry_delay_seconds=0,
                )

        self.assertEqual(popen_mock.call_count, 1)

    def test_openrecon_dockerfile_resolves_python_for_runtime_command(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dockerfile_path = pathlib.Path(tmpdir) / 'OpenRecon.dockerfile'
            openrecon_build.write_openrecon_dockerfile(
                'openmsk:0.1.2',
                dockerfile_path,
                base_label([config_parameter()]),
            )

            dockerfile_text = dockerfile_path.read_text()

        self.assertIn('FROM openmsk:0.1.2', dockerfile_text)
        self.assertIn('resolve_openrecon_python', dockerfile_text)
        self.assertIn('python3 python python3.11', dockerfile_text)
        self.assertIn('OPENRECON_PYTHON', dockerfile_text)
        self.assertNotIn('exec python3 /opt/code/python-ismrmrd-server/main.py', dockerfile_text)

    def test_python_resolver_executes_override_and_fallback_contract(self):
        resolver = openrecon_build.create_openrecon_python_resolver_script()
        script = f'set -eu\n{resolver}\nprintf "%s\\n" "$OPENRECON_PYTHON"\n'

        with tempfile.TemporaryDirectory() as tmpdir:
            root = pathlib.Path(tmpdir)
            bin_dir = root / 'bin'
            bin_dir.mkdir()
            valid_py = bin_dir / 'python'
            valid_py.write_text('#!/bin/sh\nexit 0\n')
            valid_py.chmod(0o755)
            invalid_py = bin_dir / 'python3'
            invalid_py.write_text('#!/bin/sh\nexit 1\n')
            invalid_py.chmod(0o755)
            override_py = root / 'custom-python'
            override_py.write_text('#!/bin/sh\nexit 0\n')
            override_py.chmod(0o755)

            base_env = {'PATH': f'{bin_dir}:/usr/bin:/bin'}

            # Unset OPENRECON_PYTHON skips python3 (missing ismrmrd) and picks python.
            fallback = subprocess.run(
                ['/bin/sh', '-c', script], env=base_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(fallback.returncode, 0, fallback.stderr)
            self.assertEqual(fallback.stdout.strip(), 'python')

            # Valid explicit override is preserved.
            preserved = subprocess.run(
                ['/bin/sh', '-c', script],
                env={**base_env, 'OPENRECON_PYTHON': str(override_py)},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(preserved.returncode, 0, preserved.stderr)
            self.assertEqual(preserved.stdout.strip(), str(override_py))

            # Invalid explicit override fails closed instead of falling back to another Python.
            rejected = subprocess.run(
                ['/bin/sh', '-c', script],
                env={**base_env, 'OPENRECON_PYTHON': str(invalid_py)},
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(rejected.returncode, 0)

    def test_fire_startup_script_executes_directly_with_image_environment(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = pathlib.Path(tmpdir)
            (root / 'ismrmrd.py').write_text('')
            env_script = root / 'image-env.sh'
            env_script.write_text(
                f'export OPENRECON_PYTHON={shlex.quote(sys.executable)}\n'
                f'export PYTHONPATH={shlex.quote(tmpdir)}\n'
                'export IMAGE_VALUE=loaded\n'
            )
            command = (
                '"$OPENRECON_PYTHON" -c '
                + shlex.quote(
                    'import os; print(os.environ["IMAGE_VALUE"]); '
                    'print(os.environ["LOG_PATH"]); print(os.environ["FIRE_LOG_PATH"])'
                )
            )
            with mock.patch.object(openrecon_build, 'FIRE_ENV_SCRIPT_PATH', str(env_script)):
                script = openrecon_build.create_fire_startup_script_text(command)
            script_path = root / 'startup.sh'
            script_path.write_text(script.replace('/usr/sbin/ldconfig', ':'))
            script_path.chmod(0o755)
            log_path = root / 'logs' / 'server.log'
            environment = os.environ.copy()
            environment.pop(openrecon_build.FIRE_STARTUP_VALIDATION_ENV, None)

            result = subprocess.run(
                [str(script_path), str(log_path)], env=environment,
                capture_output=True, text=True, check=True,
            )

            self.assertEqual(result.stdout.splitlines(), ['loaded', str(log_path), str(log_path)])
            self.assertTrue(log_path.parent.is_dir())
            environment[openrecon_build.FIRE_STARTUP_VALIDATION_ENV] = '1'
            validated = subprocess.run(
                [str(script_path), str(log_path)], env=environment,
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(validated.stdout, '')

    def test_fire_startup_executable_skips_env_and_exec_prefixes_and_rejects_invalid_commands(self):
        cases = [
            ('/opt/conda/bin/python3 /opt/code/python-ismrmrd-server/main.py -v -l "$LOG_PATH"', '/opt/conda/bin/python3'),
            ('FOO=1 env BAR=2 exec /opt/conda/bin/python3 main.py', '/opt/conda/bin/python3'),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                self.assertEqual(openrecon_build.get_fire_startup_executable(command), expected)

        for invalid in ('', 'FOO=1 BAR=2', 'exec env', 'unterminated "quote'):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    openrecon_build.get_fire_startup_executable(invalid)


class ExperimentalRawValidationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.label_path = pathlib.Path(self.directory.name) / 'label.json'
        self.schema_path = REPO_ROOT / 'recipes' / 'OpenReconSchema_1.1.0.json'
        self.label = json.loads((REPO_ROOT / 'recipes' / 'b0map' / 'OpenReconLabel.json').read_text())
        self.label['general']['version'] = '1.0.0'
        for key in ('production_identifier', 'material_number'):
            self.label['general']['regulatory_information'][key] = '1.0.0'
        self.label['reconstruction'].update(emitter='raw', injector='raw', content_qualification_type='RESEARCH')

    def validate(self, experimental=False):
        self.label_path.write_text(json.dumps(self.label))
        return openrecon_build.validateJson(
            self.label_path, self.schema_path, experimental_raw_return=experimental,
        )

    def test_only_explicit_extension_accepts_raw_without_modifying_schema(self):
        before = self.schema_path.read_bytes()
        self.assertFalse(self.validate())
        self.assertTrue(self.validate(True))
        self.assertEqual(before, self.schema_path.read_bytes())
        openrecon_build.validate_openrecon_label_metadata(self.label)

    def test_extension_preserves_types_and_research_contract(self):
        for field, value in [('emitter', 'image'), ('content_qualification_type', 'PRODUCT'),
                             ('injector', 'raww'), ('port', '9002'), ('can_use_gpu', 'false')]:
            with self.subTest(field=field):
                original = self.label['reconstruction'][field]
                self.label['reconstruction'][field] = value
                self.assertFalse(self.validate(True))
                self.label['reconstruction'][field] = original

    def test_opt_in_leaves_image_labels_unchanged(self):
        self.label['reconstruction'].update(emitter='image', injector='image')
        self.assertTrue(self.validate())
        self.assertTrue(self.validate(True))


class FireBundleOutputTests(unittest.TestCase):
    def test_move_directory_contents_renames_without_copying(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            stage = tmp / 'fire-bundle-stage'
            (stage / 'Ice' / 'fire' / 'chroot').mkdir(parents=True)
            image = stage / 'Ice' / 'fire' / 'chroot' / 'FIRE_test.img'
            image.write_bytes(b'image')
            (stage / 'INSTALL_FIRE.txt').write_text('install')
            image_inode = image.stat().st_ino
            output = tmp / 'fire' / 'FIRE_test'
            output.mkdir(parents=True)
            (output / 'stale.txt').write_text('old build')

            openrecon_build.move_directory_contents(stage, output)

            moved_image = output / 'Ice' / 'fire' / 'chroot' / 'FIRE_test.img'
            self.assertEqual(moved_image.read_bytes(), b'image')
            self.assertEqual(moved_image.stat().st_ino, image_inode)
            self.assertEqual((output / 'INSTALL_FIRE.txt').read_text(), 'install')
            self.assertFalse((output / 'stale.txt').exists())
            self.assertEqual(list(stage.iterdir()), [])

    def test_build_fire_bundle_stage_moves_fire_image_without_copying(self):
        label = base_label([config_parameter()])
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            stage_dir = tmp / 'stage'
            recipe_dir = tmp / 'recipe'
            stage_dir.mkdir()
            recipe_dir.mkdir()
            fire_img = tmp / 'FIRE_neurodesk_test_V1.0.0.img'
            docs = tmp / 'OpenRecon_neurodesk_test_V1.0.0.pdf'
            fire_img.write_bytes(b'fire-image-data')
            docs.write_bytes(b'pdf-data')
            image_inode = fire_img.stat().st_ino

            openrecon_build.build_fire_bundle_stage(
                stage_dir=stage_dir,
                fire_img_path=fire_img,
                fire_ini_name=openrecon_build.get_fire_ini_filename('test'),
                fire_ini_text='[chroot]\n',
                install_text='install\n',
                docs_source_path=docs,
                json_data=label,
                package_name='test',
                recipe_dir=recipe_dir,
            )

            staged_img = stage_dir / 'Ice' / 'fire' / 'chroot' / fire_img.name
            self.assertTrue(staged_img.is_file())
            self.assertEqual(staged_img.read_bytes(), b'fire-image-data')
            self.assertEqual(staged_img.stat().st_ino, image_inode)
            self.assertFalse(fire_img.exists())


class PackageWith7zTests(unittest.TestCase):
    def _write_fake_7z(self, script_path, python_body):
        script_path.write_text(
            '#!/bin/sh\n'
            f'exec {shlex.quote(sys.executable)} -c {shlex.quote(python_body)} "$@"\n'
        )
        script_path.chmod(0o755)

    def test_package_with_7z_does_not_deadlock_on_large_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            input_file = tmp / 'input.bin'
            input_file.write_bytes(b'x' * 1024)
            output_zip = tmp / 'bundle.zip'
            fake_7z = tmp / 'fake_7z.sh'
            self._write_fake_7z(
                fake_7z,
                'import pathlib, sys; '
                r'sys.stdout.write("A" * (160 * 1024) + "\n"); sys.stdout.flush(); '
                r'sys.stderr.write("B" * (64 * 1024) + "\n"); sys.stderr.flush(); '
                r'pathlib.Path(sys.argv[4]).write_bytes(b"PK\x05\x06" + b"\x00" * 18)',
            )

            openrecon_build.package_with_7z(
                str(fake_7z),
                str(output_zip),
                [input_file.name],
                cwd=str(tmp),
            )

            self.assertTrue(output_zip.is_file())
            self.assertTrue(output_zip.read_bytes().startswith(b'PK\x05\x06'))

    def test_package_with_7z_captures_large_output_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            input_file = tmp / 'input.bin'
            input_file.write_bytes(b'x' * 1024)
            output_zip = tmp / 'bundle.zip'
            fake_7z = tmp / 'fake_7z.sh'
            self._write_fake_7z(
                fake_7z,
                'import sys; '
                r'sys.stdout.write("A" * (160 * 1024) + "\n"); sys.stdout.flush(); '
                r'sys.stderr.write("B" * (64 * 1024) + "\nFINAL_ERROR_MARKER\n"); sys.stderr.flush(); '
                'sys.exit(2)',
            )

            with self.assertRaises(subprocess.CalledProcessError) as context:
                openrecon_build.package_with_7z(
                    str(fake_7z),
                    str(output_zip),
                    [input_file.name],
                    cwd=str(tmp),
                )

            self.assertEqual(context.exception.returncode, 2)
            self.assertGreater(len(context.exception.output), 128 * 1024)
            self.assertIn('FINAL_ERROR_MARKER', context.exception.output)


if __name__ == '__main__':
    unittest.main()
