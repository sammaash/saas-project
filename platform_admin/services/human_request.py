"""The customer-asks-for-a-person detector now lives in ``saas.human_request`` (T1056) so the bot
engine and the webhook share one list of phrasings. This module keeps the old import path."""

from saas.human_request import (  # noqa: F401
    ACKNOWLEDGEMENT,
    NO_CONTACT_ACKNOWLEDGEMENT,
    has_staff_contact,
    is_human_request,
)
