import json
import unittest
from dataclasses import replace
from pathlib import Path

from central_brain.contracts import ConfigV1, FeatureFlags, ModelTarget, Scope, SearchResult, SearchState
from central_brain.onboarding import NODES, SetupError, VerifiedTarget

TARGET = VerifiedTarget('https://sample.atlassian.net', 'ba01b007-16ad-40c2-8962-345678901234',
                        '123', 'OBS', {}, 'fake-reader', None)


class Contracts(unittest.TestCase):
    def test_v1_round_trip_and_independent_models(self):
        config = ConfigV1(TARGET, ranker=ModelTarget('openai', 'ranker'),
                          writer=ModelTarget('anthropic', 'writer'))
        self.assertEqual(ConfigV1.from_dict(config.to_dict()), config)
        self.assertFalse(config.features.recall)
        self.assertFalse(config.features.auto_write)

    def test_truthy_text_and_unknown_version_fail_closed(self):
        data = ConfigV1(TARGET).to_dict()
        data['features']['auto_write'] = 'true'
        with self.assertRaisesRegex(SetupError, 'boolean'):
            ConfigV1.from_dict(data)
        with self.assertRaisesRegex(SetupError, 'version'):
            ConfigV1.from_dict(data | {'schema_version': 2})

    def test_publication_cannot_arm_without_verified_publisher_model_and_node(self):
        features = FeatureFlags(auto_write=True)
        with self.assertRaisesRegex(SetupError, 'verified publisher'):
            ConfigV1(TARGET, 'twg', features)
        target = replace(TARGET, publisher_account_id='fake-writer')
        with self.assertRaisesRegex(SetupError, 'writer model'):
            ConfigV1(target, 'twg', features)
        with self.assertRaisesRegex(SetupError, 'mapped space node'):
            ConfigV1(target, 'twg', features, writer=ModelTarget('anthropic', 'writer'))
        with self.assertRaisesRegex(SetupError, 'ranker'):
            ConfigV1(replace(target, nodes={'Kherep': '7'}), features=features, writer=ModelTarget('anthropic', 'writer'))

    def test_model_recall_requires_explicit_ranker(self):
        with self.assertRaisesRegex(SetupError, 'ranker'):
            ConfigV1(TARGET, features=FeatureFlags(recall=True))
        self.assertTrue(ConfigV1(TARGET, search_backend='twg', features=FeatureFlags(recall=True)).features.recall)

    def test_profile_space_tenant_each_participate_in_scope(self):
        scope = Scope.bind(Path('profile-a'), TARGET)
        for home, target in [(Path('profile-b'), TARGET), (Path('profile-a'), replace(TARGET, space_id='97')),
                             (Path('profile-a'), replace(TARGET, cloud_id='11345678-1234-1234-1234-123456789123'))]:
            self.assertNotEqual(Scope.bind(home, target), scope)

    def test_verified_empty_not_interchangeable_with_failure(self):
        self.assertNotEqual(SearchResult(SearchState.VERIFIED_EMPTY), SearchResult(SearchState.UNAVAILABLE))
        with self.assertRaises(ValueError):
            SearchResult(SearchState.HITS)

    def test_published_schemas_name_the_same_nodes(self):
        root = Path(__file__).resolve().parents[1]
        config = json.loads((root / 'config.v1.schema.json').read_text(encoding='utf-8'))
        writer = json.loads((root / 'observation.provisional.schema.json').read_text(encoding='utf-8'))
        self.assertEqual(tuple(config['properties']['target']['properties']['nodes']['properties']), NODES)
        self.assertEqual(tuple(writer['properties']['findings']['items']['properties']['node']['enum']), NODES)
