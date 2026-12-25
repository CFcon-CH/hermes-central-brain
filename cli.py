"""``hermes central-brain check`` and ``resend``. Hermes offers them in every profile that uses Central Brain as its memory provider."""
from pathlib import Path
import sys


def _check(_args):
    from .central_brain import watch

    try:
        overdue = watch.check()
    except Exception as error:  # Its text may name a path, and this goes to a chat.
        where = f' bei {Path(error.filename).name}' if isinstance(error, OSError) and error.filename else ''
        sys.exit(f'Central Brain: Prüfung gescheitert ({type(error).__name__}{where}), überfällige Beobachtungen sind gerade nicht erkennbar.')
    if overdue:
        print(overdue)


def _resend(_args):
    from .central_brain import watch

    sent, left = watch.resend()
    print(f'Sending again: {", ".join(sent) or "nothing waits"}')
    if left:
        print('Left alone, because Auto-Observe is off in their profile or just being switched, their board cannot be read '
              f'or the brain profile is missing: {", ".join(left)}')


def register_cli(parser):
    commands = parser.add_subparsers(dest='central_brain_command', required=True)
    for name, run, text in (('check', _check, 'List overdue observations, print nothing if there are none'),
                            ('resend', _resend, 'Send every waiting hand-off again now, including parked, closed and deleted cards')):
        commands.add_parser(name, help=text).set_defaults(func=run)
