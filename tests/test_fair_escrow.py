"""Direct-mode tests for FairEscrow (no chain, no LLM — mocked).

Covers: creation + validation, funding, happy-path approval, dispute
adjudication via mocked LLM (pay / refund / split, incl. URL evidence
fetched over mocked web), and both timeout/liveness paths.
"""

import json
from datetime import datetime, timedelta, timezone

ONE_GEN = 10**18
DAY = 24 * 3600


from eth_utils import to_checksum_address


def to_hex(addr):
    """EIP-55 checksummed hex, matching the contract's Address.as_hex."""
    if hasattr(addr, "as_hex"):
        return addr.as_hex
    if isinstance(addr, (bytes, bytearray)):
        return to_checksum_address(bytes(addr))
    return to_checksum_address(addr)


def _make_funded(direct_vm, contract, client, freelancer, amount=ONE_GEN):
    """Create + fund an escrow. Returns the escrow id."""
    # Direct-mode VM does not credit vm.value to the contract balance on
    # payable calls (on-chain it does), so fund the contract explicitly
    # for the _pay() balance guard. Escrow accounting itself is in state.
    direct_vm.deal(direct_vm._contract_address, 10**24)
    direct_vm.sender = client
    direct_vm.value = 0
    escrow_id = contract.create_escrow(
        to_hex(freelancer), "Build a landing page with a contact form", 7 * DAY, 3 * DAY
    )
    direct_vm.value = amount
    contract.fund_escrow(escrow_id)
    direct_vm.value = 0
    return escrow_id


def _warp_hours(direct_vm, hours):
    target = datetime.now(timezone.utc) + timedelta(hours=hours)
    direct_vm.warp(target.isoformat().replace("+00:00", "Z"))


def _mock_adjudication(direct_vm, verdict, pct, reason_code):
    direct_vm.mock_llm(
        r".*impartial freelance-work adjudicator.*",
        json.dumps(
            {
                "verdict": verdict,
                "freelancer_pct": pct,
                "reason_code": reason_code,
            }
        ),
    )


# ---------------------------------------------------------------------------
# Creation
# ---------------------------------------------------------------------------


def test_create_escrow(direct_vm, direct_deploy, direct_alice, direct_bob):
    contract = direct_deploy("contracts/fair_escrow.py")
    direct_vm.sender = direct_alice
    escrow_id = contract.create_escrow(
        to_hex(direct_bob), "Build a landing page", 7 * DAY, 3 * DAY
    )
    assert contract.get_escrow_count() == 1
    escrow = contract.get_escrow(escrow_id)
    assert escrow["status"] == "CREATED"
    assert escrow["client"] == to_hex(direct_alice)
    assert escrow["freelancer"] == to_hex(direct_bob)
    assert escrow["amount_wei"] == 0
    assert escrow["description"] == "Build a landing page"
    assert escrow["deadline"] > escrow["created_at"]
    assert escrow["deadline"] - escrow["created_at"] == 7 * DAY


def test_create_escrow_rejects_self_deal(direct_vm, direct_deploy, direct_alice):
    contract = direct_deploy("contracts/fair_escrow.py")
    direct_vm.sender = direct_alice
    with direct_vm.expect_revert("freelancer must differ from client"):
        contract.create_escrow(
            to_hex(direct_alice), "Build a landing page", 7 * DAY, 3 * DAY
        )


def test_create_escrow_rejects_empty_description(
    direct_vm, direct_deploy, direct_alice, direct_bob
):
    contract = direct_deploy("contracts/fair_escrow.py")
    direct_vm.sender = direct_alice
    with direct_vm.expect_revert("description must not be empty"):
        contract.create_escrow(to_hex(direct_bob), "   ", 7 * DAY, 3 * DAY)


def test_create_escrow_rejects_bad_windows(
    direct_vm, direct_deploy, direct_alice, direct_bob
):
    contract = direct_deploy("contracts/fair_escrow.py")
    direct_vm.sender = direct_alice
    with direct_vm.expect_revert("work deadline must be between 1 hour and 90 days"):
        contract.create_escrow(to_hex(direct_bob), "Build a landing page", 60, 3 * DAY)
    with direct_vm.expect_revert("review window must be between 1 hour and 30 days"):
        contract.create_escrow(
            to_hex(direct_bob), "Build a landing page", 7 * DAY, 60
        )


# ---------------------------------------------------------------------------
# Funding
# ---------------------------------------------------------------------------


def test_fund_escrow(direct_vm, direct_deploy, direct_alice, direct_bob):
    contract = direct_deploy("contracts/fair_escrow.py")
    escrow_id = _make_funded(direct_vm, contract, direct_alice, direct_bob)
    escrow = contract.get_escrow(escrow_id)
    assert escrow["status"] == "FUNDED"
    assert escrow["amount_wei"] == ONE_GEN


def test_fund_only_client_and_once(
    direct_vm, direct_deploy, direct_alice, direct_bob
):
    contract = direct_deploy("contracts/fair_escrow.py")
    direct_vm.sender = direct_alice
    escrow_id = contract.create_escrow(
        to_hex(direct_bob), "Build a landing page", 7 * DAY, 3 * DAY
    )
    direct_vm.sender = direct_bob
    direct_vm.value = ONE_GEN
    with direct_vm.expect_revert("only the client can fund this escrow"):
        contract.fund_escrow(escrow_id)
    direct_vm.sender = direct_alice
    direct_vm.value = 0
    with direct_vm.expect_revert("fund with a positive GEN amount"):
        contract.fund_escrow(escrow_id)
    direct_vm.value = ONE_GEN
    contract.fund_escrow(escrow_id)
    with direct_vm.expect_revert("escrow is not awaiting funding"):
        contract.fund_escrow(escrow_id)
    direct_vm.value = 0


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_happy_path_approve(direct_vm, direct_deploy, direct_alice, direct_bob):
    contract = direct_deploy("contracts/fair_escrow.py")
    escrow_id = _make_funded(direct_vm, contract, direct_alice, direct_bob)
    direct_vm.sender = direct_bob
    contract.submit_work(escrow_id, "Done: https://example.com/landing-page")
    escrow = contract.get_escrow(escrow_id)
    assert escrow["status"] == "SUBMITTED"
    assert escrow["review_deadline"] > 0
    direct_vm.sender = direct_alice
    contract.approve_work(escrow_id)
    escrow = contract.get_escrow(escrow_id)
    assert escrow["status"] == "RELEASED"
    assert escrow["verdict"] == "PAY_FREELANCER"
    assert escrow["freelancer_pct"] == 100


def test_submit_work_guards(direct_vm, direct_deploy, direct_alice, direct_bob):
    contract = direct_deploy("contracts/fair_escrow.py")
    escrow_id = _make_funded(direct_vm, contract, direct_alice, direct_bob)
    direct_vm.sender = direct_alice
    with direct_vm.expect_revert("only the freelancer can submit work"):
        contract.submit_work(escrow_id, "done")
    direct_vm.sender = direct_bob
    with direct_vm.expect_revert("evidence must not be empty"):
        contract.submit_work(escrow_id, "   ")
    contract.submit_work(escrow_id, "done")
    with direct_vm.expect_revert("escrow is not awaiting work"):
        contract.submit_work(escrow_id, "done again")


def test_approve_only_client_and_only_submitted(
    direct_vm, direct_deploy, direct_alice, direct_bob
):
    contract = direct_deploy("contracts/fair_escrow.py")
    escrow_id = _make_funded(direct_vm, contract, direct_alice, direct_bob)
    direct_vm.sender = direct_bob
    with direct_vm.expect_revert("only the client can approve the work"):
        contract.approve_work(escrow_id)
    contract.submit_work(escrow_id, "done")
    direct_vm.sender = direct_bob
    with direct_vm.expect_revert("only the client can approve the work"):
        contract.approve_work(escrow_id)


# ---------------------------------------------------------------------------
# Dispute + AI adjudication (mocked LLM)
# ---------------------------------------------------------------------------


def test_dispute_pay_freelancer(direct_vm, direct_deploy, direct_alice, direct_bob):
    contract = direct_deploy("contracts/fair_escrow.py")
    escrow_id = _make_funded(direct_vm, contract, direct_alice, direct_bob)
    direct_vm.sender = direct_bob
    contract.submit_work(escrow_id, "Landing page done, all sections live.")
    direct_vm.sender = direct_alice
    contract.raise_dispute(escrow_id, "The contact form does not send emails.")
    assert contract.get_escrow(escrow_id)["status"] == "DISPUTED"
    _mock_adjudication(direct_vm, "PAY_FREELANCER", 100, "WORK_MATCHES_DESCRIPTION")
    verdict = contract.adjudicate(escrow_id)
    assert verdict == "PAY_FREELANCER"
    escrow = contract.get_escrow(escrow_id)
    assert escrow["status"] == "RELEASED"
    assert escrow["freelancer_pct"] == 100
    assert escrow["verdict_reason"] == "WORK_MATCHES_DESCRIPTION"


def test_dispute_refund_client(direct_vm, direct_deploy, direct_alice, direct_bob):
    contract = direct_deploy("contracts/fair_escrow.py")
    escrow_id = _make_funded(direct_vm, contract, direct_alice, direct_bob)
    direct_vm.sender = direct_bob
    contract.submit_work(escrow_id, "trust me bro")
    direct_vm.sender = direct_alice
    contract.raise_dispute(escrow_id, "Nothing was delivered.")
    _mock_adjudication(direct_vm, "REFUND_CLIENT", 0, "WORK_MISSING")
    verdict = contract.adjudicate(escrow_id)
    assert verdict == "REFUND_CLIENT"
    escrow = contract.get_escrow(escrow_id)
    assert escrow["status"] == "REFUNDED"
    assert escrow["freelancer_pct"] == 0


def test_dispute_split(direct_vm, direct_deploy, direct_alice, direct_bob):
    contract = direct_deploy("contracts/fair_escrow.py")
    escrow_id = _make_funded(direct_vm, contract, direct_alice, direct_bob)
    direct_vm.sender = direct_bob
    contract.submit_work(escrow_id, "Homepage done, contact form missing.")
    direct_vm.sender = direct_alice
    contract.raise_dispute(escrow_id, "Only half the agreed scope is done.")
    _mock_adjudication(direct_vm, "SPLIT", 50, "WORK_PARTIAL")
    verdict = contract.adjudicate(escrow_id)
    assert verdict == "SPLIT"
    escrow = contract.get_escrow(escrow_id)
    assert escrow["status"] == "SPLIT"
    assert escrow["freelancer_pct"] == 50


def test_dispute_with_url_evidence_fetches_page(
    direct_vm, direct_deploy, direct_alice, direct_bob
):
    contract = direct_deploy("contracts/fair_escrow.py")
    escrow_id = _make_funded(direct_vm, contract, direct_alice, direct_bob)
    direct_vm.sender = direct_bob
    contract.submit_work(escrow_id, "https://example.com/landing-page")
    direct_vm.sender = direct_alice
    contract.raise_dispute(escrow_id, "Check whether the page really exists.")
    direct_vm.mock_web(
        r".*example\.com/landing-page.*",
        {"status": 200, "body": "Landing page with working contact form."},
    )
    _mock_adjudication(direct_vm, "PAY_FREELANCER", 100, "WORK_MATCHES_DESCRIPTION")
    verdict = contract.adjudicate(escrow_id)
    assert verdict == "PAY_FREELANCER"
    assert contract.get_escrow(escrow_id)["status"] == "RELEASED"


def test_adjudicate_requires_dispute(
    direct_vm, direct_deploy, direct_alice, direct_bob
):
    contract = direct_deploy("contracts/fair_escrow.py")
    escrow_id = _make_funded(direct_vm, contract, direct_alice, direct_bob)
    with direct_vm.expect_revert("escrow is not in dispute"):
        contract.adjudicate(escrow_id)


def test_dispute_only_by_parties(
    direct_vm, direct_deploy, direct_alice, direct_bob, direct_charlie
):
    contract = direct_deploy("contracts/fair_escrow.py")
    escrow_id = _make_funded(direct_vm, contract, direct_alice, direct_bob)
    direct_vm.sender = direct_bob
    contract.submit_work(escrow_id, "done")
    direct_vm.sender = direct_charlie
    with direct_vm.expect_revert("only a party to this escrow can dispute it"):
        contract.raise_dispute(escrow_id, "I am not involved")


# ---------------------------------------------------------------------------
# Timeouts / liveness
# ---------------------------------------------------------------------------


def test_refund_after_work_deadline(
    direct_vm, direct_deploy, direct_alice, direct_bob
):
    contract = direct_deploy("contracts/fair_escrow.py")
    escrow_id = _make_funded(direct_vm, contract, direct_alice, direct_bob)
    direct_vm.sender = direct_alice
    with direct_vm.expect_revert("work deadline has not passed yet"):
        contract.claim_refund_after_deadline(escrow_id)
    _warp_hours(direct_vm, 8 * 24)  # past the 7-day work deadline
    contract.claim_refund_after_deadline(escrow_id)
    escrow = contract.get_escrow(escrow_id)
    assert escrow["status"] == "REFUNDED"
    assert escrow["verdict"] == "REFUND_CLIENT"


def test_submit_after_deadline_fails(
    direct_vm, direct_deploy, direct_alice, direct_bob
):
    contract = direct_deploy("contracts/fair_escrow.py")
    escrow_id = _make_funded(direct_vm, contract, direct_alice, direct_bob)
    _warp_hours(direct_vm, 8 * 24)
    direct_vm.sender = direct_bob
    with direct_vm.expect_revert("work deadline has passed"):
        contract.submit_work(escrow_id, "too late")


def test_release_after_review_timeout(
    direct_vm, direct_deploy, direct_alice, direct_bob
):
    contract = direct_deploy("contracts/fair_escrow.py")
    escrow_id = _make_funded(direct_vm, contract, direct_alice, direct_bob)
    direct_vm.sender = direct_bob
    contract.submit_work(escrow_id, "done")
    with direct_vm.expect_revert("review window has not closed yet"):
        contract.claim_release_after_review_timeout(escrow_id)
    _warp_hours(direct_vm, 4 * 24)  # past the 3-day review window
    contract.claim_release_after_review_timeout(escrow_id)
    escrow = contract.get_escrow(escrow_id)
    assert escrow["status"] == "RELEASED"
    assert escrow["freelancer_pct"] == 100


def test_dispute_after_review_window_fails(
    direct_vm, direct_deploy, direct_alice, direct_bob
):
    contract = direct_deploy("contracts/fair_escrow.py")
    escrow_id = _make_funded(direct_vm, contract, direct_alice, direct_bob)
    direct_vm.sender = direct_bob
    contract.submit_work(escrow_id, "done")
    _warp_hours(direct_vm, 4 * 24)
    direct_vm.sender = direct_alice
    with direct_vm.expect_revert("review window has closed"):
        contract.raise_dispute(escrow_id, "too late to dispute")


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def test_get_escrows_lists_all(
    direct_vm, direct_deploy, direct_alice, direct_bob, direct_charlie
):
    contract = direct_deploy("contracts/fair_escrow.py")
    _make_funded(direct_vm, contract, direct_alice, direct_bob)
    direct_vm.sender = direct_alice
    contract.create_escrow(
        to_hex(direct_charlie), "Write docs", 7 * DAY, 3 * DAY
    )
    assert contract.get_escrow_count() == 2
    escrows = contract.get_escrows()
    assert len(escrows) == 2
    assert escrows["1"]["status"] == "FUNDED"
    assert escrows["2"]["status"] == "CREATED"


def test_get_missing_escrow_fails(direct_vm, direct_deploy):
    contract = direct_deploy("contracts/fair_escrow.py")
    with direct_vm.expect_revert("escrow not found"):
        contract.get_escrow(99)
