"""``hermes central-brain resend``. Hermes offers it in every profile that uses Central Brain as its memory provider."""


def _resend(_args):
    from .central_brain import watch

    sent, gone = watch.resend()
    print(f'Sending again: {", ".join(sent) or "nothing waits"}')
    if gone:
        print(f'Deleted from the board, their text is lost: {", ".join(gone)}')


def register_cli(parser):
    commands = parser.add_subparsers(dest='central_brain_command', required=True)
    commands.add_parser('resend', help='Send every waiting hand-off again now, including parked and closed cards',
                        ).set_defaults(func=_resend)
