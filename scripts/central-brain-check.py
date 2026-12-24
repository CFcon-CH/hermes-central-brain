"""Reminder for overdue Central Brain observations, for a Hermes cron job without a model.

Hermes starts only scripts from the ``scripts`` folder of its home, so this file is copied there. It is the command
``hermes central-brain check`` in the profile of the job. What that prints goes to the chat of the job, and no output means
no message. If the check itself fails, the job fails, and Hermes reports that as well.
"""
import sys

sys.argv[1:] = ['central-brain', 'check']

from hermes_cli.main import main  # noqa: E402  It looks at the arguments when it is imported.

main()
