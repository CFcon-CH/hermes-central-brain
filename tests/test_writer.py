import json
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from central_brain.contracts import ConfigV1, FeatureFlags, ModelTarget, Scope, TurnEvidence
from central_brain.onboarding import VerifiedTarget

TARGET = VerifiedTarget('https://fixture.atlassian.net', 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
                        '20', 'TEST', '30', 'reader', 'publisher')
CFG = ConfigV1(TARGET, features=FeatureFlags(True, True), ranker=ModelTarget('ranker', 'ranking'),
               writer=ModelTarget('writer', 'writing'))
SCOPE = Scope.bind(Path.cwd(), TARGET)
BRIEF = 'The parser accepts an empty list without a fallback.'
TURN = TurnEvidence(SCOPE, 'local-instance', 'local-session', 'local-turn', BRIEF)


def deadline():
    return time.monotonic() + 5


def model(payload):
    return Mock(return_value=SimpleNamespace(text=json.dumps(payload), provider='writer', model='writing'))


class WriterTests(unittest.TestCase):
    def test_valid_empty_only_sends_brief_on_writer_route(self):
        from central_brain.observation_writer import ObservationWriter
        complete = model({'findings': []})
        self.assertEqual(ObservationWriter(CFG, SCOPE, complete).extract(TURN, deadline=deadline()), ())
        args = complete.call_args.kwargs
        self.assertEqual((args['provider'], args['model']), ('writer', 'writing'))
        self.assertEqual(args['messages'][-1]['content'], json.dumps({'evidence': BRIEF, 'candidate_page_ids': []}))

    def test_evidence_provenance_and_label_categories_are_local(self):
        from central_brain.observation_writer import ObservationWriter
        writer = ObservationWriter(CFG, SCOPE, model({'findings': [{'quote': BRIEF}]}))
        relayed, = writer.extract(TURN, deadline=deadline())
        measured, = writer.extract(replace(TURN, measured=True), deadline=deadline())
        self.assertEqual((relayed.provenance, measured.provenance), ('relayed', 'measured'))
        self.assertEqual(measured.evidence_labels, ('evidence-measured',))
        self.assertEqual(measured.status_author_labels, ('status-author-central-brain',))
        self.assertEqual(measured.runtime_labels, ('runtime-hermes',))

    def test_schema_and_grounding_reject_inventions(self):
        from central_brain.observation_writer import ObservationWriter, ObservationError
        for payload in ({'findings': None}, {'findings': [{'quote': 'Invented evidence of success'}]},
                        {'findings': [{'quote': BRIEF, 'provenance': 'measured'}]},
                        {'findings': [{'quote': BRIEF, 'candidate_page_ids': ['99']}]},
                        {'findings': [], 'target': '30'}):
            with self.subTest(payload=payload), self.assertRaises(ObservationError):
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

    def test_mismatched_model_attribution_is_not_accepted(self):
        from central_brain.observation_writer import ObservationWriter, ObservationError
        complete = model({'findings': []})
        complete.return_value.provider = 'different'
        with self.assertRaises(ObservationError):
            ObservationWriter(CFG, SCOPE, complete).extract(TURN, deadline=deadline())
