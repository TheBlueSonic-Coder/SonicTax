# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Keep optional investor notes separate from required decision references."""

NO_SUPPORTING_NOTE = 'Investor decision recorded without a supporting note.'


def decision_reference(note):
    """Older review records require a reference even when the note is blank."""
    return note if note and note.strip() else NO_SUPPORTING_NOTE


def editable_note(reference):
    return '' if reference == NO_SUPPORTING_NOTE else reference
