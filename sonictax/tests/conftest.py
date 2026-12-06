# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Keep synthetic statement imports independent of the live HMRC publication."""
from functools import partial

import pytest

import hmrc_funds


@pytest.fixture(autouse=True)
def offline_hmrc_fund_list(monkeypatch):
    def unavailable(_url):
        raise OSError('No live HMRC requests from the regression suite.')

    monkeypatch.setattr(hmrc_funds, 'refresh', partial(hmrc_funds.refresh, retrieve=unavailable))
