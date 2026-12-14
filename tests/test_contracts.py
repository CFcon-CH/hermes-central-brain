import json
import unittest
from dataclasses import replace
from pathlib import Path

from central_brain.contracts import ConfigV2, ConnectorTarget, FeatureFlags, ModelTarget, Scope, SearchResult, SearchState
from central_brain.onboarding import NODES, SetupError, node_map, numeric_id, valid_uuid
from central_brain.transport import Binding

TARGET = ConnectorTarget(Binding(None, 'fixture-account', 'https://sample.atlassian.net'), '123', 'OBS', {})


class Contracts(unittest.TestCase):
    def test_v2_round_trip_and_independent_models(self):
        config = ConfigV2(replace(TARGET, nodes={'Operations': '17'}), FeatureFlags(False, True),
                          ModelTarget('rank', 'one'), ModelTarget('write', 'two'))
        self.assertEqual(ConfigV2.from_dict(config.to_dict()), config)
        self.assertFalse(config.features.recall)
        self.assertTrue(config.features.auto_write)

    def test_truthy_text_and_unknown_version_fail_closed(self):
        data = ConfigV2(TARGET, FeatureFlags()).to_dict()
        data['features']['auto_write'] = 'true'
        with self.assertRaisesRegex(SetupError, 'boolean'):
            ConfigV2.from_dict(data)
        with self.assertRaises(SetupError):
            ConfigV2.from_dict(data | {'schema_version': 3})

    def test_auto_write_requires_explicit_models_and_nodes(self):
        for ranker, writer, nodes in (('rank', None, {'Operations': '17'}), ('rank', 'write', {}),
                                      (None, 'write', {'Operations': '17'})):
            with self.assertRaises(SetupError):
                ConfigV2(replace(TARGET, nodes=nodes), FeatureFlags(auto_write=True),
                         ModelTarget(ranker, 'one') if ranker else None, ModelTarget(writer, 'two') if writer else None)

    def test_profile_space_site_each_participate_in_scope(self):
        scope = Scope.bind(Path('profile-a'), TARGET)
        other = replace(TARGET.binding, site='https://other.atlassian.net')
        for home, target in [(Path('profile-b'), TARGET), (Path('profile-a'), replace(TARGET, space_id='97')),
                             (Path('profile-a'), replace(TARGET, binding=other))]:
            self.assertNotEqual(Scope.bind(home, target), scope)

    def test_verified_empty_not_interchangeable_with_failure(self):
        self.assertNotEqual(SearchResult(SearchState.VERIFIED_EMPTY), SearchResult(SearchState.UNAVAILABLE))
        for state, truncated in ((SearchState.HITS, False), (SearchState.VERIFIED_EMPTY, True)):
            with self.assertRaises(ValueError):
                SearchResult(state, truncated=truncated)

    def test_published_schemas_name_the_same_nodes(self):
        root = Path(__file__).resolve().parents[1]
        config = json.loads((root / 'config.v2.schema.json').read_text(encoding='utf-8'))
        writer = json.loads((root / 'observation.provisional.schema.json').read_text(encoding='utf-8'))
        self.assertEqual(tuple(config['properties']['target']['properties']['nodes']['properties']), NODES)
        self.assertEqual(tuple(writer['properties']['findings']['items']['properties']['node']['enum']), NODES)

    def test_recall_budget_defaults_to_fifteen_and_allows_lower_limits(self):
        config = ConfigV2(TARGET, FeatureFlags())
        data = config.to_dict()
        self.assertEqual(data.pop('recall_timeout_seconds'), 15)
        self.assertEqual(ConfigV2.from_dict(data), config)
        self.assertEqual(ConfigV2.from_dict(data | {'recall_timeout_seconds': 9}).recall_timeout_seconds, 9)
        for value in (0, 16, True, '15'):
            with self.subTest(value=value), self.assertRaisesRegex(SetupError, 'recall timeout'):
                ConfigV2.from_dict(data | {'recall_timeout_seconds': value})
        schema = json.loads((Path(__file__).resolve().parents[1] / 'config.v2.schema.json').read_text(encoding='utf-8'))
        field = schema['properties']['recall_timeout_seconds']
        self.assertEqual((field['minimum'], field['default'], field['maximum']), (1, 15, 15))

    def test_config_rejects_noncanonical_destination_and_implicit_model(self):
        with self.assertRaisesRegex(SetupError, 'Non-canonical'):
            replace(TARGET, space_id=123)
        with self.assertRaisesRegex(SetupError, 'Invalid space key'):
            replace(TARGET, space_key='bad key')
        with self.assertRaisesRegex(SetupError, 'Explicit Hermes'):
            ModelTarget('default', 'model')

    def test_config_rejects_unknown_fields_and_missing_flags(self):
        data = ConfigV2(TARGET, FeatureFlags()).to_dict()
        with self.assertRaisesRegex(SetupError, 'Invalid Central Brain configuration fields'):
            ConfigV2.from_dict(data | {'unexpected': True})
        with self.assertRaisesRegex(SetupError, 'Both Central Brain feature flags'):
            ConfigV2.from_dict(data | {'features': {'recall': False}})

    def test_identifiers_and_node_keys_are_canonical(self):
        self.assertEqual(numeric_id(17), '17')
        with self.assertRaisesRegex(SetupError, 'Invalid space or page ID'):
            numeric_id('017')
        with self.assertRaisesRegex(SetupError, 'node name'):
            node_map({'Unknown': '17'})
        for value in ('invalid', '00000000-0000-0000-0000-000000000000', None):
            with self.subTest(value=value), self.assertRaisesRegex(SetupError, 'canonical UUID'):
                valid_uuid(value)
