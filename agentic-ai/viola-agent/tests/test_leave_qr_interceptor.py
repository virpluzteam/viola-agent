"""Tests for the leave quick-reply interceptor regex and verb mapping."""

from __future__ import annotations

import re

import pytest

from main import _LEAVE_QR_RE, _LEAVE_VERB_ACTION


@pytest.mark.parametrize(
    "payload,verb,request_id",
    [
        ("leave.agree.req-123", "agree", "req-123"),
        ("leave.disagree.req-456", "disagree", "req-456"),
        ("leave.approve.abc-789", "approve", "abc-789"),
        ("leave.reject.xyz-000", "reject", "xyz-000"),
        ("leave.verify.hr-001", "verify", "hr-001"),
        ("leave.refute.hr-002", "refute", "hr-002"),
        ("leave.agree.some-long-uuid-1234-5678", "agree", "some-long-uuid-1234-5678"),
    ],
)
def test_leave_qr_regex_matches_valid_payloads(payload, verb, request_id):
    m = _LEAVE_QR_RE.match(payload)
    assert m is not None
    assert m.group(1) == verb
    assert m.group(2) == request_id


@pytest.mark.parametrize(
    "payload",
    [
        "leave.unknown.req-1",
        "task.agree.req-1",
        "leave.agree",
        "leave.agree.",
        "notleave.agree.req-1",
        "",
        "hello world",
    ],
)
def test_leave_qr_regex_rejects_invalid_payloads(payload):
    m = _LEAVE_QR_RE.match(payload)
    assert m is None


def test_verb_action_mapping():
    assert _LEAVE_VERB_ACTION["agree"] == "approve"
    assert _LEAVE_VERB_ACTION["approve"] == "approve"
    assert _LEAVE_VERB_ACTION["verify"] == "approve"
    assert _LEAVE_VERB_ACTION["disagree"] == "reject"
    assert _LEAVE_VERB_ACTION["reject"] == "reject"
    assert _LEAVE_VERB_ACTION["refute"] == "reject"


def test_all_regex_verbs_have_action_mapping():
    regex_verbs = {"agree", "disagree", "approve", "reject", "verify", "refute"}
    assert set(_LEAVE_VERB_ACTION.keys()) == regex_verbs
