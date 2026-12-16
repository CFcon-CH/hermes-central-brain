import json
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from central_brain.contracts import Candidate, ConfigV2, ConnectorTarget, FeatureFlags, ModelTarget, Scope, TurnEvidence
from central_brain.transport import ServiceBinding

TARGET = ConnectorTarget(ServiceBinding('codex', 'publisher', 'https://fixture.atlassian.net', 'fixture-cloud'),
                         '20', 'TEST', {'Operations': '30'})
CFG = ConfigV2(TARGET, features=FeatureFlags(True, True), ranker=ModelTarget('ranker', 'ranking'),
               writer=ModelTarget('writer', 'writing'))
SCOPE = Scope.bind(Path.cwd(), TARGET)
BRIEF = 'The parser accepts an empty list without a fallback.'
SESSION = 'local-session'
TURN_ID = '671a62e4-9c44-4c10-b8a3-d2397f36dc64'
STAMP = '2026-01-02T03:04:05Z'
SHA = '0123456789abcdef0123456789abcdef01234567'
TURN = TurnEvidence(SCOPE, 'local-instance', SESSION, TURN_ID, BRIEF, STAMP)
RELATED = Candidate(SCOPE, '41', TARGET.site + '/wiki/pages/viewpage.action?pageId=41', 'Parser fallback notes')
FOUND = {'findings': [{'quote': BRIEF, 'node': 'Operations'}]}


def deadline():
    return time.monotonic() + 60


def model(payload):
    return Mock(return_value=SimpleNamespace(text=json.dumps(payload), provider='writer', model='writing'))


class WriterTests(unittest.TestCase):
    def test_privacy_filter_rejects_keywords_in_context(self):
        from central_brain.observation_writer import safe_brief

        for brief in (
            'The vault passphrase is correct-horse-battery-staple-orbit.',
            'The db_password is correct-horse-battery-staple-orbit.',
            'The client_secret value is plumb-crane-ivory-mantle-dusk.',
            'The access_token is plumb-crane-ivory-mantle-dusk.',
            'The openai_api_key is plumb-crane-ivory-mantle-dusk.',
            'The private_key is plumb-crane-ivory-mantle-dusk.',
            'The credential is plumb-crane-ivory-mantle-dusk.',
            'The credentials are plumb-crane-ivory-mantle-dusk.',
            'The pwd is plumb-crane-ivory-mantle-dusk.',
            'The TOKEN_value is plumb-crane-ivory-mantle-dusk.',
            'The password policy applies here.',
            'The api tokens are stored in the gateway config.',
            'The secrets are rotated by the platform team.',
            'passwords: rotate them every quarter for the hub.',
            'The passphrases must be rotated quarterly.',
            'The api_keys setting is managed centrally.',
            'The private keys must be rotated quarterly.',
        ):
            with self.subTest(brief=brief):
                self.assertFalse(safe_brief(brief))

    def test_privacy_filter_admits_identifiers_without_context_keywords(self):
        from central_brain.observation_writer import safe_brief

        for brief in (
            'memory.central_brain_mirror_opt_in is true on the hub profile.',
            'The host name is north-regional-worker-farm.',
            'The passwordless workflow is enabled.',
            'The tokenizer uses the default parser.',
            'The mytoken2 parser is enabled.',
        ):
            with self.subTest(brief=brief):
                self.assertTrue(safe_brief(brief))

    def test_privacy_filter_admits_long_lowercase_identifiers(self):
        from central_brain.observation_writer import safe_brief

        for identifier in ('memory.central_brain_mirror_opt_in', 'observation_writer_related_search',
                           'observation-writer-related-search', 'aa.' + 'g' * 77):
            for brief in (identifier, f'The setting is {identifier}.', f'The setting is `{identifier}`.'):
                with self.subTest(brief=brief):
                    self.assertTrue(safe_brief(brief))

    def test_privacy_filter_rejects_trailing_dot_inside_long_inline_identifier(self):
        from central_brain.observation_writer import safe_brief

        for brief in ('The setting is `observation_writer_related_search.`',
                      'The setting is observation_writer_related.`search.`'):
            with self.subTest(brief=brief):
                self.assertFalse(safe_brief(brief))
        self.assertTrue(safe_brief('The setting uses `parser.`'))
        self.assertTrue(safe_brief('The setting is observation_writer_related.`search`.'))

    def test_privacy_filter_rejects_formatted_hex(self):
        from central_brain.observation_writer import safe_brief

        self.assertFalse(safe_brief('The fixture value is abcdefab-cdef-abcd-efab-cdefabcdefab.'))

    def test_privacy_filter_rejects_long_non_identifiers(self):
        from central_brain.observation_writer import safe_brief

        name = 'observation_writer_related_search'
        cases = ('abcdef' * 6, ('abcdef' * 6) + '.parser', 'VGhpcyBpcyBhIGZpeHR1cmU0Mg==',
                 'ghp_' + name, 'sk-' + name, 'ns.ghp_' + name, 'ObservationWriterRelatedSearch',
                 'observation_Writer_related_search', 'observation_x_related_search', 'g' * 30,
                 'aa.' + 'g' * 78, ('parser.' * 12) + 'config', 'observation_writer2_related_search',
                 name + '.v2', 'UPPER.' + name, 'observation__writer_related_search', 'ns..' + name,
                 '+' + name, name + '/path', name + '=', 'eyJhbGci.eyJzdWIi.MTIzNDU2Nzg5')
        for word in cases:
            with self.subTest(word=word):
                self.assertFalse(safe_brief(f'The fixture value is {word}.'))

    def test_inline_identifiers_do_not_bypass_private_material_rules(self):
        from central_brain.observation_writer import safe_brief

        self.assertTrue(safe_brief('The `fixture.parser` uses the `_fallback` adapter.'))
        for private in ('`password`', '`api-key`', '`authorization`', '`secret`',
                        '`abcdefghijklmnopqrstuvwxyz012345`', 'a@example.invalid', 'www.example.invalid',
                        'https://example.invalid', r'C:\private', '/private', '<sample>', '+1 (202) 555-0147',
                        '｀parser｀', '`parser', '``parser``', '```parser```', r'\`parser`', '`two words`',
                        f'`parser`@{SHA}', 'a\tvalue'):
            with self.subTest(private=private):
                skip = Mock()
                self.assertFalse(safe_brief(f'The `fixture` rule rejects {private} in inputs.', on_privacy_skip=skip))
                skip.assert_called_once_with()

    def test_valid_empty_only_sends_brief_nodes_and_related_titles(self):
        from central_brain.observation_writer import ObservationWriter
        complete = model({'findings': []})
        writer = ObservationWriter(CFG, SCOPE, complete)
        self.assertEqual(writer.extract(TURN, deadline=deadline()), ())
        args = complete.call_args.kwargs
        self.assertEqual((args['provider'], args['model']), ('writer', 'writing'))
        self.assertEqual(json.loads(args['messages'][-1]['content']),
                         {'evidence': BRIEF, 'nodes': ['Operations'], 'related_pages': []})
        writer.extract(replace(TURN, related_pages=(RELATED,)), deadline=deadline())
        self.assertEqual(json.loads(complete.call_args.kwargs['messages'][-1]['content'])['related_pages'],
                         [{'id': '41', 'title': 'Parser fallback notes'}])

    def test_finding_carries_turn_metadata_and_assumed_evidence(self):
        from central_brain.observation_writer import ObservationWriter, observation_labels
        payload = {'findings': [{'quote': BRIEF, 'node': 'Operations', 'related_page_ids': ['41']}]}
        finding, = ObservationWriter(CFG, SCOPE, model(payload)).extract(
            replace(TURN, related_pages=(RELATED,)), deadline=deadline())
        self.assertEqual((finding.observation, finding.evidence, finding.node, finding.session_id, finding.turn_id,
                          finding.observed_at, finding.writer, finding.revisions, finding.related_page_ids),
                         (BRIEF, 'assumed', 'Operations', SESSION, TURN_ID, STAMP, 'writer/writing', (), ('41',)))
        self.assertEqual(observation_labels(finding),
                         ('type-observation', 'evidence-assumed', 'status-author-model', 'session-local-session'))

    def test_only_measured_clean_bindings_are_confirmed(self):
        from central_brain.observation_writer import DIRTY_BINDING, ObservationWriter
        cases = (
            (f'The build of fixture-repo@{SHA} passes its parser tests.', True, 'confirmed',
             (f'fixture-repo@{SHA}',)),
            (f'The build of fixture-repo@{SHA} passes its parser tests.', False, 'assumed', (f'fixture-repo@{SHA}',)),
            (f'The build of fixture-repo@{SHA}-dirty passes its parser tests.', True, 'assumed',
             (DIRTY_BINDING,)),
            (f'Both fixture/one@{SHA} and two@{SHA}-dirty pass their tests.', True, 'assumed',
             (f'fixture/one@{SHA}', DIRTY_BINDING)),
            (f'Both one@{SHA}-dirty and two@{SHA}-dirty fail their tests.', True, 'assumed', (DIRTY_BINDING,)),
            (BRIEF, True, 'assumed', ()),
        )
        for brief, measured, evidence, bindings in cases:
            with self.subTest(brief=brief, measured=measured):
                payload = {'findings': [{'quote': brief, 'node': 'Operations'}]}
                finding, = ObservationWriter(CFG, SCOPE, model(payload)).extract(
                    replace(TURN, sanitized_brief=brief, measured=measured), deadline=deadline())
                self.assertEqual((finding.evidence, finding.revisions), (evidence, bindings))

    def test_schema_grounding_and_placement_reject_inventions(self):
        from central_brain.observation_writer import ObservationWriter, ObservationError
        for payload, code in (
            ({'findings': None}, 'invalid_model_schema'),
            ({'findings': [{'quote': BRIEF}]}, 'invalid_model_schema'),
            ({'findings': [{'quote': BRIEF, 'node': 'Operations', 'provenance': 'measured'}]}, 'invalid_model_schema'),
            ({'findings': [], 'target': '30'}, 'invalid_model_schema'),
            ({'findings': [{'quote': 'Invented evidence of success', 'node': 'Operations'}]}, 'ungrounded_finding'),
            ({'findings': [{'quote': BRIEF, 'node': 'Operations', 'related_page_ids': ['99']}]}, 'ungrounded_finding'),
            ({'findings': [{'quote': BRIEF, 'node': 'Operations', 'related_page_ids': '41'}]}, 'ungrounded_finding'),
            ({'findings': [{'quote': BRIEF, 'node': 'Kherep'}]}, 'placement_unresolved'),
            ({'findings': [{'quote': BRIEF, 'node': ['Operations']}]}, 'placement_unresolved'),
        ):
            with self.subTest(payload=payload), self.assertRaisesRegex(ObservationError, f'^{code}$'):
                ObservationWriter(CFG, SCOPE, model(payload)).extract(TURN, deadline=deadline())

    def test_privacy_and_foreign_scope_no_model_call(self):
        from central_brain.observation_writer import ObservationWriter, ObservationError
        complete = model({'findings': []})
        writer = ObservationWriter(CFG, SCOPE, complete)
        for turn in (replace(TURN, sanitized_brief='The credential is person@example.invalid'),
                     replace(TURN, scope=replace(SCOPE, space_id='999'))):
            with self.assertRaises(ObservationError):
                writer.extract(turn, deadline=deadline())
        complete.assert_not_called()

    def test_turn_brief_requires_explicit_single_bounded_evidence_line(self):
        from central_brain.observation_writer import marked_brief
        self.assertIsNone(marked_brief(BRIEF))
        self.assertEqual(marked_brief(f'Private surrounding text\nCentral Brain observation: {BRIEF}\nOther text'), BRIEF)
        self.assertIsNone(marked_brief(f'Central Brain observation: {BRIEF}\nCentral Brain observation: {BRIEF}'))
        self.assertIsNone(marked_brief('Central Brain observation: Contact person@example.invalid for details.'))
        self.assertIsNone(marked_brief('Central Brain observation: ' + 'a' * 501))

    def test_privacy_filter_admits_git_bindings_but_not_secrets(self):
        from central_brain.observation_writer import safe_brief
        for brief in (f'The parser in fixture-org/fixture-repo@{SHA} accepts empty lists.',
                      f'The dirty tree fixture-repo@{SHA}-dirty fails the parser test.'):
            with self.subTest(brief=brief):
                self.assertTrue(safe_brief(brief))
        for brief in (f'Commit {SHA} fixes the parser fallback.',
                      'Mail person@example.invalid about the parser fallback.',
                      f'Mail person@{SHA}.example about the parser fallback.',
                      f'The binding {"x" * 30}@{SHA} hides a long token.',
                      f'The key {SHA.upper()} is a private value.',
                      f'The value {SHA}0 is longer than a commit.',
                      'The api_key value is stored next to the parser.'):
            with self.subTest(brief=brief):
                self.assertFalse(safe_brief(brief))

    def test_privacy_filter_admits_standalone_calendar_dates(self):
        from central_brain.observation_writer import safe_brief

        for value in ('15.12.2026', '2026-12-15', '1.12.2026', '2026-02-28'):
            with self.subTest(value=value):
                self.assertTrue(safe_brief(f'The parser cutover is planned for ({value}).'))

    def test_privacy_filter_does_not_mask_phone_numbers_or_other_private_content(self):
        from central_brain.observation_writer import safe_brief

        for value in ('+1 (202) 555-0147', '020 7946 0958', '2026-12-15 and +1 (202) 555-0147',
                      '+2026-12-15', '+49 15.12.2026', '2026-12-15-1234', '2026-02-30',
                      '15.12.2026@fixture.invalid', '/2026-12-15'):
            with self.subTest(value=value):
                self.assertFalse(safe_brief(f'The recorded cutover value is {value}.'))

    def test_title_is_first_sentence_bounded_at_word_boundary(self):
        from central_brain.observation_writer import observation_title
        self.assertEqual(observation_title(BRIEF), 'The parser accepts an empty list without a fallback')
        self.assertEqual(observation_title('First finding holds.  Second sentence follows.'), 'First finding holds')
        words = 'word ' * 40
        self.assertEqual(observation_title(words), ('word ' * 24).strip())
        self.assertEqual(observation_title('x' * 200), 'x' * 120)
        self.assertEqual(observation_title('.' * 30), '.' * 30)

    def test_mismatched_model_attribution_is_not_accepted(self):
        from central_brain.observation_writer import ObservationWriter, ObservationError
        complete = model({'findings': []})
        complete.return_value.provider = 'different'
        with self.assertRaises(ObservationError):
            ObservationWriter(CFG, SCOPE, complete).extract(TURN, deadline=deadline())

    def test_writer_rejects_invalid_turn_metadata_before_model_io(self):
        from central_brain.observation_writer import ObservationError, ObservationWriter, marked_brief
        complete = Mock()
        self.assertIsNone(marked_brief('x' * 32_769))
        with self.assertRaisesRegex(ObservationError, 'scope_mismatch'):
            ObservationWriter(CFG, replace(SCOPE, space_id='99'), complete)
        for config, evidence, cutoff, reason in (
            (CFG, replace(TURN, measured=1), deadline(), 'invalid_evidence'),
            (CFG, replace(TURN, session_id='unlabelable session'), deadline(), 'session_label_unavailable'),
            (replace(CFG, features=FeatureFlags(), ranker=None, writer=None, target=replace(TARGET, nodes={})),
             TURN, deadline(), 'writer_not_configured'),
            (CFG, TURN, 0, 'deadline_exceeded'),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ObservationError, reason):
                ObservationWriter(config, SCOPE, complete).extract(evidence, deadline=cutoff)
        complete.assert_not_called()

    def test_writer_handles_invalid_json_and_model_failure_without_private_details(self):
        from central_brain.observation_writer import ObservationError, ObservationWriter
        for raw in ('{"findings":[],"findings":[]}', '{', None):
            complete = model({'findings': []})
            complete.return_value.text = raw
            with self.subTest(raw=raw), self.assertRaisesRegex(ObservationError, '^invalid_model_schema$'):
                ObservationWriter(CFG, SCOPE, complete).extract(TURN, deadline=deadline())
        with self.assertRaisesRegex(ObservationError, '^writer_model_unavailable$'):
            ObservationWriter(CFG, SCOPE, Mock(side_effect=RuntimeError('private fixture'))).extract(TURN, deadline=deadline())

    def test_uncited_or_invalid_publication_metadata_is_rejected(self):
        from central_brain.observation_writer import ObservationError, ObservationWriter, valid_finding
        payload = {'findings': [{'quote': BRIEF, 'node': 'Operations', 'replace_page_id': '41'}]}
        with self.assertRaisesRegex(ObservationError, 'ungrounded_replacement'):
            ObservationWriter(CFG, SCOPE, model(payload)).extract(replace(TURN, related_pages=(RELATED,)), deadline=deadline())
        finding, = ObservationWriter(CFG, SCOPE, model(FOUND)).extract(TURN, deadline=deadline())
        for change in ({'revisions': ('bad',)}, {'revisions': []}, {'turn_id': 'bad'}):
            with self.subTest(change=change):
                self.assertFalse(valid_finding(replace(finding, **change), TARGET.nodes))
