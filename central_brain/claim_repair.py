"""Inspect or abandon a single profile-local fact claim without a remote connection."""
import argparse
import json
from pathlib import Path
import re
import time

from .contracts import Scope
from .fact_journal import FactJournal
from .observation_runtime import Journal
from .observation_writer import ObservationError
from .onboarding import numeric_id, valid_uuid
from .transport import validate_site


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', required=True, type=Path, help='Stopped Hermes profile home')
    parser.add_argument('--site', required=True, help='Exact Atlassian site URL')
    parser.add_argument('--space', required=True, help='Numeric Confluence space ID')
    parser.add_argument('digest', help='Full lowercase SHA-256 digest of the sanitized brief')
    parser.add_argument('--clear-event', help='Confirm abandonment using the event UUID shown by inspection')
    args = parser.parse_args()
    if not re.fullmatch('[0-9a-f]{64}', args.digest):
        parser.error('Invalid fact digest')
    home = args.profile.resolve()
    journal = Journal(home)
    if not journal.path.is_file():
        parser.error('No publication journal in the specified profile')
    deadline = time.monotonic() + 3
    try:
        validate_site(args.site)
        facts = FactJournal(journal, Scope(args.site, numeric_id(args.space), str(home)))
        if args.clear_event is not None:
            facts.clear(args.digest, valid_uuid(args.clear_event), deadline)
            print('Claim abandoned; the original event will not be replayed.')
            return
        claim = facts.lookup(args.digest, deadline)
        if claim is None:
            parser.error('No matching fact claim')
    except ObservationError as exc:
        parser.error(str(exc))
    except ValueError:
        parser.error('Invalid site, space or event')
    print(json.dumps({'state': claim.state, 'event': claim.event, 'page_id': claim.page_id, 'version': claim.version}))


if __name__ == '__main__':
    main()
