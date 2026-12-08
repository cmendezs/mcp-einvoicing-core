"""Tests for the human-in-the-loop confirmation gate."""

from __future__ import annotations

import asyncio
import datetime
import enum
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import BaseModel, SecretStr

from mcp_einvoicing_core import confirmation
from mcp_einvoicing_core.confirmation import ConfirmationGate, ConfirmationStore

ARGS = {"invoice_id": "INV-1", "xml": "<Invoice/>"}


@pytest.fixture(autouse=True)
def _hitl_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(confirmation, "_HITL_DISABLED", False)


@pytest.fixture
def gate() -> ConfirmationGate:
    return ConfirmationGate(ConfirmationStore())


def _issue(gate: ConfirmationGate, **overrides: object) -> str:
    kwargs: dict = {"action": "submit_invoice", "summary": "Submit INV-1", "payload": ARGS}
    kwargs.update(overrides)
    return gate.pending_response(**kwargs)["token"]


class TestBinding:
    def test_same_action_and_arguments_confirm(self, gate: ConfirmationGate) -> None:
        token = _issue(gate)
        assert gate.is_confirmed(token, action="submit_invoice", payload=dict(ARGS))

    def test_argument_order_is_irrelevant(self, gate: ConfirmationGate) -> None:
        token = _issue(gate)
        reordered = dict(reversed(list(ARGS.items())))
        assert gate.is_confirmed(token, action="submit_invoice", payload=reordered)

    def test_other_action_is_rejected(self, gate: ConfirmationGate) -> None:
        token = _issue(gate)
        assert not gate.is_confirmed(token, action="delete_invoice", payload=ARGS)

    @pytest.mark.parametrize(
        "altered",
        [
            {**ARGS, "invoice_id": "INV-2"},
            {**ARGS, "xml": "<Invoice>x</Invoice>"},
            {**ARGS, "force": True},
            {"invoice_id": "INV-1"},
            {},
        ],
    )
    def test_altered_arguments_are_rejected(self, gate: ConfirmationGate, altered: dict) -> None:
        token = _issue(gate)
        assert not gate.is_confirmed(token, action="submit_invoice", payload=altered)

    def test_altered_summary_is_rejected(self, gate: ConfirmationGate) -> None:
        token = _issue(gate, payload=None)
        assert not gate.is_confirmed(token, action="submit_invoice", summary="Submit INV-2")
        assert gate.is_confirmed(token, action="submit_invoice", summary="Submit INV-1")

    def test_omitting_the_payload_does_not_skip_the_check(self, gate: ConfirmationGate) -> None:
        token = _issue(gate)
        assert not gate.is_confirmed(token, action="submit_invoice")

    def test_adding_a_payload_to_an_unbound_token_is_rejected(self, gate: ConfirmationGate) -> None:
        token = _issue(gate, payload=None)
        assert not gate.is_confirmed(token, action="submit_invoice", payload=ARGS)

    def test_legacy_check_rejects_a_payload_bound_token(self, gate: ConfirmationGate) -> None:
        # A tool that has not migrated must not accept a migrated tool's token.
        assert not gate.is_confirmed(_issue(gate))

    def test_mismatch_does_not_burn_the_token(self, gate: ConfirmationGate) -> None:
        token = _issue(gate)
        assert not gate.is_confirmed(token, action="delete_invoice", payload=ARGS)
        assert gate.is_confirmed(token, action="submit_invoice", payload=ARGS)

    def test_consumed_token_is_rejected(self, gate: ConfirmationGate) -> None:
        token = _issue(gate)
        gate.consume(token)
        assert not gate.is_confirmed(token, action="submit_invoice", payload=ARGS)

    def test_expired_token_is_rejected(
        self, gate: ConfirmationGate, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token = _issue(gate)
        later = confirmation.time.monotonic() + ConfirmationStore.TOKEN_TTL_SECONDS + 1
        monkeypatch.setattr(confirmation.time, "monotonic", lambda: later)
        assert not gate.is_confirmed(token, action="submit_invoice", payload=ARGS)

    @pytest.mark.parametrize("extra", [{"payload": ARGS}, {"summary": "Submit INV-1"}])
    def test_binding_arguments_require_an_action(self, gate: ConfirmationGate, extra: dict) -> None:
        with pytest.raises(ValueError, match="action"):
            gate.is_confirmed(_issue(gate), **extra)


class TestSingleUse:
    def _confirm(self, gate: ConfirmationGate, token: str) -> bool:
        return gate.is_confirmed(token, action="submit_invoice", payload=ARGS)

    def test_a_token_confirms_once(self, gate: ConfirmationGate) -> None:
        token = _issue(gate)
        assert self._confirm(gate, token)
        assert not self._confirm(gate, token)

    def test_legacy_check_confirms_once(self, gate: ConfirmationGate) -> None:
        token = _issue(gate, payload=None)
        assert gate.is_confirmed(token)
        assert not gate.is_confirmed(token)

    def test_concurrent_handlers_execute_once(self, gate: ConfirmationGate) -> None:
        token = _issue(gate)
        executed: list[int] = []

        async def handler(call: int) -> None:
            if not self._confirm(gate, token):
                return
            await asyncio.sleep(0)
            executed.append(call)
            gate.consume(token)

        async def run() -> None:
            await asyncio.gather(*(handler(i) for i in range(5)))

        asyncio.run(run())
        assert executed == [0]

    def test_concurrent_threads_claim_once(self, gate: ConfirmationGate) -> None:
        token = _issue(gate)
        barrier = threading.Barrier(8)

        def attempt(_: int) -> bool:
            barrier.wait()
            return self._confirm(gate, token)

        with ThreadPoolExecutor(max_workers=8) as pool:
            assert sum(pool.map(attempt, range(8))) == 1

    def test_claimed_token_is_replaced_on_retry(self, gate: ConfirmationGate) -> None:
        token = _issue(gate)
        assert self._confirm(gate, token)
        assert _issue(gate, token=token) != token

    def test_released_token_confirms_again(self, gate: ConfirmationGate) -> None:
        token = _issue(gate)
        assert self._confirm(gate, token)
        gate.release(token)
        assert self._confirm(gate, token)

    def test_release_does_not_restore_a_consumed_token(self, gate: ConfirmationGate) -> None:
        token = _issue(gate)
        assert self._confirm(gate, token)
        gate.consume(token)
        gate.release(token)
        assert not self._confirm(gate, token)

    def test_release_keeps_the_binding(self, gate: ConfirmationGate) -> None:
        token = _issue(gate)
        assert self._confirm(gate, token)
        gate.release(token)
        assert not gate.is_confirmed(token, action="delete_invoice", payload=ARGS)

    def test_matches_does_not_claim(self) -> None:
        store = ConfirmationStore()
        token = store.issue("submit_invoice", "Submit INV-1")
        assert store.matches(token, action="submit_invoice")
        assert store.is_valid(token)
        assert store.claim(token, action="submit_invoice")
        assert not store.is_valid(token)
        assert not store.matches(token, action="submit_invoice")


class TestPendingResponse:
    def test_retry_of_same_call_keeps_the_token(self, gate: ConfirmationGate) -> None:
        token = _issue(gate)
        assert _issue(gate, token=token) == token

    @pytest.mark.parametrize(
        "change",
        [
            {"action": "delete_invoice"},
            {"summary": "Submit INV-2"},
            {"payload": {**ARGS, "invoice_id": "INV-2"}},
            {"payload": None},
        ],
    )
    def test_different_call_gets_a_fresh_token(self, gate: ConfirmationGate, change: dict) -> None:
        token = _issue(gate)
        assert _issue(gate, token=token, **change) != token


class TestBackwardsCompatibility:
    def test_legacy_two_call_flow(self, gate: ConfirmationGate) -> None:
        token = gate.pending_response("submit_invoice", "Submit INV-1")["token"]
        assert gate.is_confirmed(token)

    def test_unknown_and_missing_tokens_are_rejected(self, gate: ConfirmationGate) -> None:
        assert not gate.is_confirmed(None)
        assert not gate.is_confirmed("nope")
        assert not gate.is_confirmed("nope", action="submit_invoice", payload=ARGS)

    def test_disabled_gate_accepts_everything(
        self, gate: ConfirmationGate, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(confirmation, "_HITL_DISABLED", True)
        assert gate.is_confirmed(None, action="submit_invoice", payload=ARGS)


class _Colour(enum.Enum):
    RED = "red"


class _Model(BaseModel):
    amount: Decimal
    secret: SecretStr


class TestPayloadDigest:
    @pytest.mark.parametrize(
        ("issued", "replayed"),
        [
            (1, "1"),
            (1, True),
            (1, 1.0),
            (Decimal("1"), "1"),
            (b"abc", "abc"),
            (None, "None"),
            ([1, 2], [2, 1]),
            ({1: "a"}, {"1": "a"}),
            (Path("a"), "a"),
            (datetime.date(2026, 1, 1), "2026-01-01"),
            (_Model(amount="1", secret="a"), _Model(amount="1", secret="b")),
        ],
    )
    def test_distinct_values_do_not_collide(
        self, gate: ConfirmationGate, issued: object, replayed: object
    ) -> None:
        token = _issue(gate, payload={"v": issued})
        assert not gate.is_confirmed(token, action="submit_invoice", payload={"v": replayed})
        assert gate.is_confirmed(token, action="submit_invoice", payload={"v": issued})

    def test_sets_and_enums_are_stable(self, gate: ConfirmationGate) -> None:
        token = _issue(gate, payload={"s": {"b", "a"}, "c": _Colour.RED})
        assert gate.is_confirmed(
            token, action="submit_invoice", payload={"s": {"a", "b"}, "c": _Colour.RED}
        )

    def test_unsupported_type_raises(self, gate: ConfirmationGate) -> None:
        with pytest.raises(TypeError, match="object"):
            _issue(gate, payload={"v": object()})
