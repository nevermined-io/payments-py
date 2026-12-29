"""
Unit tests for the x402 v2 in-band MCP transport (issue #203).

Covers:
- the spec-shaped payment-required tool result (structuredContent + content[0].text),
- the access-token <-> PaymentPayload round-trip used to carry the payment in
  ``_meta["x402/payment"]``,
- reading the in-band payload from request ``_meta``,
- the happy-path settlement receipt under ``_meta["x402/payment-response"]`` plus
  the Nevermined observability under ``_meta["nevermined/credits"]``,
- settlement-failure-after-execution suppressing tool content and surfacing the
  payment error.
"""

import base64
import json

import pytest
from unittest.mock import AsyncMock, MagicMock

from payments_py.x402.token import decode_access_token, encode_access_token
from payments_py.mcp import build_mcp_integration
from payments_py.mcp.utils.meta import (
    X402_PAYMENT_META_KEY,
    X402_PAYMENT_RESPONSE_META_KEY,
    NEVERMINED_CREDITS_META_KEY,
    payment_required_result,
    read_payment_payload,
)
from payments_py.mcp.utils.errors import PaymentRequiredError, SettlementFailedError
from payments_py.mcp.core.auth import PaywallAuthenticator
from payments_py.mcp.core.paywall import PaywallDecorator, _RedeemOnCloseAsyncIterator
from payments_py.mcp.core.server_manager import (
    McpServerManager,
    _get_mcp_server_class,
)
from tests.x402_responses import make_settle_response, make_verify_response

# ---------------------------------------------------------------------------
# Helpers / fakes
# ---------------------------------------------------------------------------

SAMPLE_PAYLOAD = {
    "x402Version": 2,
    "accepted": {
        "scheme": "nvm:erc4337",
        "network": "eip155:84532",
        "planId": "plan-123",
        "extra": {"agentId": "agent-9"},
    },
    "payload": {
        "signature": "0xdeadbeef",
        "authorization": {"from": "0xabc", "to": "0xdef", "value": "1"},
    },
}


def _settlement(success=True, **overrides):
    """A real ``SettleResponse`` shaped the way the facilitator answers here.

    ``order_tx`` / ``error_reason`` are deliberately left unset on the success
    shape so the receipt assertions still exercise ``exclude_none``.
    """
    shape = {
        "success": success,
        "transaction": "0xabc" if success else "",
        "credits_redeemed": "5",
        "remaining_balance": "100",
        "payer": "0x123",
    }
    if not success:
        shape["error_reason"] = "insufficient credits"
    # Merge rather than splat: `**shape, **overrides` is a duplicate-keyword
    # TypeError for any of the five names above, i.e. for 5 of the model's 8
    # fields — the caller could only override the three it did not set.
    return make_settle_response(**{**shape, **overrides})


class _FakeRequestContext:
    def __init__(self, meta):
        self.meta = meta


class _FakeServer:
    """Minimal stand-in for the low-level MCP Server."""

    def __init__(self, meta, raise_lookup=False):
        self._meta = meta
        self._raise_lookup = raise_lookup

    @property
    def request_context(self):
        if self._raise_lookup:
            raise LookupError("no active request context")
        return _FakeRequestContext(self._meta)


def _meta_with(extra: dict):
    """Build a real RequestParams.Meta carrying arbitrary _meta keys."""
    from mcp.types import RequestParams

    return RequestParams.Meta.model_validate(extra)


def _make_decorator(settlement):
    """Build a PaywallDecorator wired with mocks for a single tool call."""
    payments = MagicMock()
    payments.environment_name = "staging_sandbox"
    payments.facilitator.settle_permissions = MagicMock(return_value=settlement)

    authenticator = MagicMock()
    authenticator.authenticate = AsyncMock(
        return_value={
            "token": "tok-abc",
            "agent_id": "agent-9",
            "logical_url": "mcp://srv/tools/premium",
            "http_url": None,
            "plan_id": "plan-123",
            "subscriber_address": "0x123",
        }
    )

    credits_context = MagicMock()
    credits_context.resolve = MagicMock(return_value=5)

    decorator = PaywallDecorator(payments, authenticator, credits_context)
    decorator.configure(
        {"agentId": "agent-9", "planId": "plan-123", "serverName": "srv"}
    )
    return decorator


# ---------------------------------------------------------------------------
# (i) payment_required_result shape
# ---------------------------------------------------------------------------


class TestPaymentRequiredResult:
    def test_is_error_with_dual_representation(self):
        payment_required = {
            "x402Version": 2,
            "error": "payment required",
            "resource": {"url": "mcp://srv/tools/premium"},
            "accepts": [{"scheme": "nvm:erc4337", "planId": "plan-123"}],
        }

        result = payment_required_result(payment_required)

        assert result.isError is True
        # structuredContent carries the object verbatim.
        assert result.structuredContent == payment_required
        assert result.structuredContent["x402Version"] == 2
        assert len(result.structuredContent["accepts"]) >= 1
        # content[0].text is the JSON-stringified copy.
        assert result.content[0].type == "text"
        assert json.loads(result.content[0].text) == payment_required


# ---------------------------------------------------------------------------
# (ii) token <-> payload round-trip
# ---------------------------------------------------------------------------


class TestAccessTokenRoundTrip:
    def test_encode_decode_round_trip(self):
        token = encode_access_token(SAMPLE_PAYLOAD)
        assert decode_access_token(token) == SAMPLE_PAYLOAD

    def test_decode_recovers_foreign_encoded_token(self):
        # The property that actually matters: a token the BACKEND produced with a
        # different JSON serialization (different key order / whitespace than our
        # compact encoder) must still decode to the same payload, and re-encoding
        # it for the facilitator must preserve the payload object. (Byte-identity
        # of our own output is not the invariant; semantic recovery is.)
        foreign = (
            base64.urlsafe_b64encode(
                json.dumps(SAMPLE_PAYLOAD, indent=2, sort_keys=True).encode()
            )
            .decode()
            .rstrip("=")
        )
        assert foreign != encode_access_token(
            SAMPLE_PAYLOAD
        )  # genuinely different bytes
        assert decode_access_token(foreign) == SAMPLE_PAYLOAD
        assert (
            decode_access_token(encode_access_token(decode_access_token(foreign)))
            == SAMPLE_PAYLOAD
        )


# ---------------------------------------------------------------------------
# (iii) read_payment_payload
# ---------------------------------------------------------------------------


class TestReadPaymentPayload:
    def test_reads_inband_payload(self):
        meta = _meta_with({X402_PAYMENT_META_KEY: SAMPLE_PAYLOAD})
        server = _FakeServer(meta)
        assert read_payment_payload(server) == SAMPLE_PAYLOAD

    def test_returns_none_when_absent(self):
        meta = _meta_with({"progressToken": "abc"})
        server = _FakeServer(meta)
        assert read_payment_payload(server) is None

    def test_returns_none_when_no_meta(self):
        assert read_payment_payload(_FakeServer(None)) is None

    def test_returns_none_outside_request_context(self):
        assert read_payment_payload(_FakeServer(None, raise_lookup=True)) is None

    def test_returns_none_when_payload_not_a_dict(self):
        # A malformed in-band payload (string/list instead of an object) is
        # ignored rather than crashing the dispatcher.
        meta = _meta_with({X402_PAYMENT_META_KEY: "not-a-dict"})
        assert read_payment_payload(_FakeServer(meta)) is None


# ---------------------------------------------------------------------------
# (iv) happy-path settlement receipt
# ---------------------------------------------------------------------------


class TestPaywallSettlementReceipt:
    @pytest.mark.asyncio
    async def test_attaches_spec_and_nevermined_meta(self):
        decorator = _make_decorator(_settlement(success=True))

        def handler(args, extra, ctx):
            return {"content": [{"type": "text", "text": "ok"}]}

        protected = decorator.protect(handler, {"name": "premium", "kind": "tool"})
        result = await protected({"q": "x"}, {"requestInfo": {"headers": {}}})

        meta = result["_meta"]
        # Spec settlement receipt.
        receipt = meta[X402_PAYMENT_RESPONSE_META_KEY]
        assert receipt["success"] is True
        assert receipt["transaction"] == "0xabc"
        assert receipt["remainingBalance"] == "100"
        # exclude_none keeps the receipt tight — null-valued keys are dropped.
        assert "orderTx" not in receipt and "errorReason" not in receipt
        # Nevermined-namespaced observability.
        nvm = meta[NEVERMINED_CREDITS_META_KEY]
        assert nvm["success"] is True
        assert nvm["creditsRedeemed"] == "5"
        assert nvm["remainingBalance"] == "100"
        assert nvm["planId"] == "plan-123"
        # Absent on a credits settle that carried neither — omitted, not None,
        # so a consumer can tell "absent" from "present and empty".
        assert "billingModel" not in nvm and "orderTx" not in nvm
        # The tool content is preserved on success.
        assert result["content"][0]["text"] == "ok"

    @pytest.mark.asyncio
    async def test_payg_receipt_carries_billing_model_and_order_tx(self):
        """A pay-as-you-go settle DID charge the buyer, yet reports "0" credits.

        The plan holds no credit balance, so ``creditsRedeemed`` is "0" on a
        successful charge. Without ``billingModel`` on this key a consumer cannot
        tell that from a credits settle that burned nothing — and retrying a card
        charge that already succeeded is exactly the thing to avoid.
        See nevermined-io/nvm-monorepo#2999.
        """
        decorator = _make_decorator(
            _settlement(
                success=True,
                transaction="pi_3U6tgrBYvSRKcV421ehH4bnX",
                credits_redeemed="0",
                remaining_balance="0",
                billing_model="pay-as-you-go",
                order_tx="pi_3U6tgrBYvSRKcV421ehH4bnX",
            )
        )

        def handler(args, extra, ctx):
            return {"content": [{"type": "text", "text": "ok"}]}

        protected = decorator.protect(handler, {"name": "premium", "kind": "tool"})
        result = await protected({"q": "x"}, {"requestInfo": {"headers": {}}})

        nvm = result["_meta"][NEVERMINED_CREDITS_META_KEY]
        # The discriminator, and the reference that actually proves the charge.
        assert nvm["billingModel"] == "pay-as-you-go"
        assert nvm["orderTx"] == "pi_3U6tgrBYvSRKcV421ehH4bnX"
        # The trap this guards: a successful charge reporting "0" credits.
        assert nvm["success"] is True
        assert nvm["creditsRedeemed"] == "0"
        assert nvm["remainingBalance"] == "0"

    @pytest.mark.asyncio
    async def test_credits_receipt_carries_the_explicit_discriminator(self):
        """The `credits` value itself, which nothing else in this class covers.

        The two tests above cover ``billing_model`` ABSENT (read as credits) and
        ``"pay-as-you-go"``. Neither asserts that an explicit ``"credits"``
        actually reaches ``nevermined/credits`` — so the PR introducing the
        discriminator left the one value its own docs example shows untested.

        Low functional risk, since the emit check is value-agnostic — which is
        exactly why it needs a test rather than an argument: nothing would have
        caught a regression that dropped only this value.
        """
        decorator = _make_decorator(
            _settlement(
                success=True,
                transaction="0xabc",
                credits_redeemed="5",
                remaining_balance="95",
                billing_model="credits",
            )
        )

        def handler(args, extra, ctx):
            return {"content": [{"type": "text", "text": "ok"}]}

        protected = decorator.protect(handler, {"name": "premium", "kind": "tool"})
        result = await protected({"q": "x"}, {"requestInfo": {"headers": {}}})

        nvm = result["_meta"][NEVERMINED_CREDITS_META_KEY]
        assert nvm["billingModel"] == "credits"
        assert nvm["creditsRedeemed"] == "5"
        assert nvm["remainingBalance"] == "95"


# ---------------------------------------------------------------------------
# (v) settlement failure after execution
# ---------------------------------------------------------------------------


class TestSettlementFailureSuppressesContent:
    @pytest.mark.asyncio
    async def test_raises_settlement_failed_and_dispatch_suppresses_content(self):
        decorator = _make_decorator(_settlement(success=False))

        def handler(args, extra, ctx):
            return {"content": [{"type": "text", "text": "secret-paid-result"}]}

        protected = decorator.protect(handler, {"name": "premium", "kind": "tool"})

        with pytest.raises(SettlementFailedError) as exc_info:
            await protected({"q": "x"}, {"requestInfo": {"headers": {}}})

        # SettlementFailedError is a PaymentRequiredError carrying PaymentRequired.
        err = exc_info.value
        assert isinstance(err, PaymentRequiredError)
        assert err.payment_required["x402Version"] == 2
        assert err.payment_required["error"] == "settlement failed"
        # The PaymentRequired reflects the authenticated plan and resource.
        assert err.payment_required["accepts"][0]["planId"] == "plan-123"
        assert err.payment_required["resource"]["url"] == "mcp://srv/tools/premium"

        # The tool dispatcher converts it into an error tool result that does
        # NOT contain the executed tool's content.
        result = payment_required_result(err.payment_required)
        assert result.isError is True
        assert result.structuredContent["x402Version"] == 2
        serialized = json.dumps([c.model_dump() for c in result.content]) + json.dumps(
            result.structuredContent
        )
        assert "secret-paid-result" not in serialized


# ---------------------------------------------------------------------------
# (vi) auth-side PaymentRequired with real `accepts` from agent plans
# ---------------------------------------------------------------------------


class TestAuthBuildsPaymentRequired:
    @pytest.mark.asyncio
    async def test_missing_header_payment_required_lists_plans(self):
        payments = MagicMock()
        payments.environment_name = "staging_sandbox"
        payments.agents.get_agent_plans = MagicMock(
            return_value={
                "plans": [
                    {"planId": "plan-123", "metadata": {"main": {"name": "Basic"}}},
                    {"planId": "plan-456", "metadata": {"main": {"name": "Pro"}}},
                ]
            }
        )
        auth = PaywallAuthenticator(payments)

        with pytest.raises(PaymentRequiredError) as exc_info:
            await auth.authenticate(
                {"requestInfo": {"headers": {}}},
                {},
                "agent-9",
                "srv",
                "premium",
                "tool",
                {},
            )

        pr = exc_info.value.payment_required
        plan_ids = [a.get("planId") for a in pr["accepts"]]
        assert "plan-123" in plan_ids and "plan-456" in plan_ids
        assert "Basic" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_no_agent_id_builds_accepts_from_configured_plan(self):
        """agentId optional: with NO agentId + a configured planId, the real auth
        path advertises the configured plan and the error stays 'payment required'
        (not 'plans unavailable'); get_agent_plans must NOT be called."""
        payments = MagicMock()
        payments.environment_name = "staging_sandbox"
        payments.agents.get_agent_plans = MagicMock(
            side_effect=AssertionError(
                "get_agent_plans must not be called without agentId"
            )
        )
        auth = PaywallAuthenticator(payments)

        with pytest.raises(PaymentRequiredError) as exc_info:
            await auth.authenticate(
                {"requestInfo": {"headers": {}}},  # no auth header -> payment-required
                {"planId": "plan-x"},
                None,  # no agentId
                "srv",
                "premium",
                "tool",
                {},
            )

        pr = exc_info.value.payment_required
        assert [a.get("planId") for a in pr["accepts"]] == ["plan-x"]
        assert pr["error"] == "payment required"

    @pytest.mark.asyncio
    async def test_plan_lookup_error_still_valid_and_logged(self, caplog):
        payments = MagicMock()
        payments.environment_name = "staging_sandbox"
        payments.agents.get_agent_plans = MagicMock(
            side_effect=RuntimeError("backend 500")
        )
        auth = PaywallAuthenticator(payments)

        with caplog.at_level("ERROR"):
            with pytest.raises(PaymentRequiredError) as exc_info:
                await auth.authenticate(
                    {"requestInfo": {"headers": {}}},
                    {},
                    "agent-9",
                    "srv",
                    "premium",
                    "tool",
                    {},
                )

        # Still a structurally-valid PaymentRequired, AND the swallowed backend
        # failure is logged (not silently masked as "user hasn't paid").
        assert exc_info.value.payment_required["x402Version"] == 2
        assert "Failed to fetch agent plans" in caplog.text
        # A backend outage is surfaced as "plans unavailable", NOT a clean 402,
        # so the empty accepts list isn't read by the client as "free".
        assert exc_info.value.payment_required["error"] == "plans unavailable"
        # The fallback accepts shape is exactly one entry with an empty plan id;
        # guards against an empty-accepts regression at the integration point.
        accepts = exc_info.value.payment_required["accepts"]
        assert len(accepts) == 1 and accepts[0]["planId"] == ""


# ---------------------------------------------------------------------------
# (vii) free / no-credit path skips the spec settlement receipt
# ---------------------------------------------------------------------------


class TestFreeCallNoReceipt:
    @pytest.mark.asyncio
    async def test_no_settlement_receipt_for_free_call(self):
        decorator = _make_decorator(_settlement(success=True))
        # Zero credits → no settlement happens.
        decorator._credits.resolve = MagicMock(return_value=0)

        def handler(args, extra, ctx):
            return {"content": [{"type": "text", "text": "free"}]}

        protected = decorator.protect(handler, {"name": "premium", "kind": "tool"})
        result = await protected({"q": "x"}, {"requestInfo": {"headers": {}}})

        meta = result["_meta"]
        assert X402_PAYMENT_RESPONSE_META_KEY not in meta
        assert meta[NEVERMINED_CREDITS_META_KEY]["success"] is True
        assert result["content"][0]["text"] == "free"


# ---------------------------------------------------------------------------
# (viii) the REAL dispatcher wiring (McpServerManager.call_tool)
# ---------------------------------------------------------------------------


def _make_dispatch_payments(settlement):
    payments = MagicMock()
    payments.environment_name = "staging_sandbox"
    payments.facilitator.verify_permissions = MagicMock(
        return_value=make_verify_response(is_valid=True)
    )
    payments.facilitator.settle_permissions = MagicMock(return_value=settlement)
    payments.agents.get_agent_plans = MagicMock(
        return_value={"plans": [{"planId": "plan-123"}]}
    )
    payments.mcp = build_mcp_integration(payments)
    return payments


async def _build_dispatch_manager(payments, *, on_log=None, on_redeem_error="ignore"):
    """Build a real ``McpServerManager`` with one registered tool and the real
    ``call_tool`` dispatcher wired up (without binding an HTTP port)."""
    recorded = {}

    async def tool_handler(args, extra=None, ctx=None):
        recorded["extra"] = extra
        return {"content": [{"type": "text", "text": "secret-paid-result"}]}

    manager = McpServerManager(payments)
    manager._config = {"agentId": "agent-9", "planId": "plan-123", "serverName": "srv"}
    manager._log = on_log
    manager.register_tool(
        "premium",
        {"description": "x", "inputSchema": {"type": "object"}},
        tool_handler,
        {"credits": 5, "onRedeemError": on_redeem_error},
    )
    server_class = await _get_mcp_server_class()
    manager._mcp_server = server_class(name="srv", version="1.0.0")
    await manager._register_handlers_with_paywall()
    return manager, recorded


async def _invoke_call_tool(manager, *, inband_payload=None, session_headers=None):
    from mcp.types import CallToolRequest
    from mcp.shared.context import RequestContext
    from mcp.server.lowlevel.server import request_ctx

    if session_headers is not None:
        sm = MagicMock()
        sm.get_current_request_context = MagicMock(
            return_value={"headers": session_headers}
        )
        manager._session_manager = sm

    meta = (
        _meta_with({X402_PAYMENT_META_KEY: inband_payload}) if inband_payload else None
    )
    ctx_token = request_ctx.set(
        RequestContext(
            request_id=1,
            meta=meta,
            session=MagicMock(),
            lifespan_context=None,
        )
    )
    try:
        handler = manager._mcp_server.request_handlers[CallToolRequest]
        req = CallToolRequest(
            method="tools/call", params={"name": "premium", "arguments": {}}
        )
        server_result = await handler(req)
    finally:
        request_ctx.reset(ctx_token)
    return server_result.root  # CallToolResult


class TestDispatcherInBand:
    @pytest.mark.asyncio
    async def test_inband_payload_reencoded_to_bearer(self):
        payments = _make_dispatch_payments(_settlement(success=True))
        manager, recorded = await _build_dispatch_manager(payments)

        result = await _invoke_call_tool(manager, inband_payload=SAMPLE_PAYLOAD)

        # The handler received the in-band payload re-encoded as a Bearer token.
        expected = "Bearer " + encode_access_token(SAMPLE_PAYLOAD)
        assert recorded["extra"]["requestInfo"]["headers"]["authorization"] == expected
        assert not result.isError

    @pytest.mark.asyncio
    async def test_payment_required_converted_to_error_result(self):
        payments = _make_dispatch_payments(_settlement(success=False))
        manager, _ = await _build_dispatch_manager(payments)

        result = await _invoke_call_tool(manager, inband_payload=SAMPLE_PAYLOAD)

        # SettlementFailedError → spec-shaped error tool result, no paid content.
        assert result.isError is True
        assert result.structuredContent["x402Version"] == 2
        blob = json.dumps([c.model_dump() for c in result.content]) + json.dumps(
            result.structuredContent
        )
        assert "secret-paid-result" not in blob

    @pytest.mark.asyncio
    async def test_header_fallback_when_no_inband_payload(self):
        logs = []
        payments = _make_dispatch_payments(_settlement(success=True))
        manager, recorded = await _build_dispatch_manager(payments, on_log=logs.append)

        token = encode_access_token(SAMPLE_PAYLOAD)
        result = await _invoke_call_tool(
            manager, session_headers={"authorization": f"Bearer {token}"}
        )

        # No in-band payload → the deprecated Authorization-header path is used,
        # and a deprecation notice is logged.
        assert (
            recorded["extra"]["requestInfo"]["headers"]["authorization"]
            == f"Bearer {token}"
        )
        assert any("deprecated" in m.lower() for m in logs)
        assert not result.isError

    @pytest.mark.asyncio
    async def test_inband_preserves_non_auth_request_headers(self):
        # Regression: the in-band path must override ONLY the Authorization
        # header and forward the rest of the request context to the user handler
        # (tenant/tracing/custom headers), mirroring the TS sibling. Replacing
        # `extra` wholesale silently dropped them on the in-band transport.
        payments = _make_dispatch_payments(_settlement(success=True))
        manager, recorded = await _build_dispatch_manager(payments)

        result = await _invoke_call_tool(
            manager,
            inband_payload=SAMPLE_PAYLOAD,
            session_headers={"x-tenant-id": "acme", "x-trace-id": "t-1"},
        )

        headers = recorded["extra"]["requestInfo"]["headers"]
        # In-band token is injected as the Authorization header...
        assert headers["authorization"] == "Bearer " + encode_access_token(
            SAMPLE_PAYLOAD
        )
        # ...without dropping the rest of the request context.
        assert headers["x-tenant-id"] == "acme"
        assert headers["x-trace-id"] == "t-1"
        assert not result.isError


# ---------------------------------------------------------------------------
# (ix) onRedeemError "propagate" raises Misconfiguration
# ---------------------------------------------------------------------------


class TestOnRedeemErrorPropagate:
    @pytest.mark.asyncio
    async def test_propagate_raises_misconfiguration(self):
        from payments_py.mcp.utils.errors import ERROR_CODES

        decorator = _make_decorator(None)
        # settle_permissions throws → with onRedeemError "propagate" the paywall
        # raises a JSON-RPC Misconfiguration (-32002) rather than suppressing.
        decorator._payments.facilitator.settle_permissions = MagicMock(
            side_effect=RuntimeError("settle boom")
        )

        def handler(args, extra, ctx):
            return {"content": [{"type": "text", "text": "ok"}]}

        protected = decorator.protect(
            handler,
            {"name": "premium", "kind": "tool", "onRedeemError": "propagate"},
        )

        with pytest.raises(Exception) as exc_info:
            await protected({"q": "x"}, {"requestInfo": {"headers": {}}})

        assert getattr(exc_info.value, "code", None) == ERROR_CODES["Misconfiguration"]


# ---------------------------------------------------------------------------
# (x) settle primary->fallback retry uses the HTTP URL, not the verb
# ---------------------------------------------------------------------------


class TestSettleFallbackRetry:
    @pytest.mark.asyncio
    async def test_fallback_uses_http_url_not_verb(self):
        http_url = "https://api.example.com/tools/premium"
        settle_mock = MagicMock(
            side_effect=[RuntimeError("primary boom"), _settlement(success=True)]
        )
        payments = MagicMock()
        payments.environment_name = "staging_sandbox"
        payments.facilitator.settle_permissions = settle_mock

        authenticator = MagicMock()
        authenticator.authenticate = AsyncMock(
            return_value={
                "token": "tok-abc",
                "agent_id": "agent-9",
                "logical_url": "mcp://srv/tools/premium",
                "http_url": http_url,
                "plan_id": "plan-123",
                "subscriber_address": "0x123",
            }
        )
        credits_context = MagicMock()
        credits_context.resolve = MagicMock(return_value=5)

        decorator = PaywallDecorator(payments, authenticator, credits_context)
        decorator.configure(
            {"agentId": "agent-9", "planId": "plan-123", "serverName": "srv"}
        )

        def handler(args, extra, ctx):
            return {"content": [{"type": "text", "text": "ok"}]}

        protected = decorator.protect(handler, {"name": "premium", "kind": "tool"})
        result = await protected({"q": "x"}, {"requestInfo": {"headers": {}}})

        # Primary (logical) settle threw; the fallback retried against the HTTP
        # URL — not the literal verb. Guards the swapped fallbackEndpoint/httpVerb
        # arg-order regression the TS sibling fixed.
        assert settle_mock.call_count == 2
        fallback_pr = settle_mock.call_args_list[1].kwargs["payment_required"]
        assert fallback_pr.resource.url == http_url
        assert fallback_pr.resource.url != "POST"
        # Both attempts settle under one key, so a first attempt that charged is
        # not charged again.
        keys = [c.kwargs["idempotency_key"] for c in settle_mock.call_args_list]
        assert keys[0] and keys[0] == keys[1]
        assert result["content"][0]["text"] == "ok"


# ---------------------------------------------------------------------------
# (xi) streaming redeem-on-close (settlement for streaming tools)
# ---------------------------------------------------------------------------


class TestStreamingRedeemOnClose:
    @pytest.mark.asyncio
    async def test_redeem_runs_on_stream_completion(self):
        calls = []

        async def src():
            yield 1
            yield 2

        async def on_finally():
            calls.append(1)
            return {"success": True, "creditsRedeemed": "5"}

        it = _RedeemOnCloseAsyncIterator(src(), on_finally)
        assert [x async for x in it] == [1, 2]
        assert calls == [1]
        assert it._credits_result["success"] is True

    @pytest.mark.asyncio
    async def test_redeem_runs_once_on_early_close(self):
        calls = []

        async def src():
            yield 1
            yield 2
            yield 3

        async def on_finally():
            calls.append(1)
            return {"success": True}

        it = _RedeemOnCloseAsyncIterator(src(), on_finally)
        async for _ in it:
            break
        await it.aclose()
        # Settled exactly once — not redeemed twice on early close.
        assert calls == [1]


# ---------------------------------------------------------------------------
# (xii) in-band payload size bound (defense-in-depth on untrusted input)
# ---------------------------------------------------------------------------


class TestReadPaymentPayloadSizeBound:
    def test_oversized_payload_rejected(self):
        big = {"x402Version": 2, "blob": "A" * (64 * 1024 + 100)}
        server = _FakeServer(_meta_with({X402_PAYMENT_META_KEY: big}))
        assert read_payment_payload(server) is None


# ---------------------------------------------------------------------------
# (xiii) agentId optional — planId is the required server config (plan-centric)
# ---------------------------------------------------------------------------


class TestAgentIdOptional:
    @pytest.mark.asyncio
    async def test_works_with_plan_id_and_no_agent_id(self):
        # A server configured with planId and NO agentId must NOT raise the
        # misconfiguration error; verify/settle run plan-only (the facilitator is
        # plan-centric — proven against staging).
        decorator = _make_decorator(_settlement(success=True))
        decorator.config = {"planId": "plan-123", "agentId": "", "serverName": "srv"}

        def handler(args, extra, ctx):
            return {"content": [{"type": "text", "text": "ok"}]}

        protected = decorator.protect(handler, {"name": "premium", "kind": "tool"})
        result = await protected({"q": "x"}, {"requestInfo": {"headers": {}}})

        assert result["content"][0]["text"] == "ok"
        assert result["_meta"][X402_PAYMENT_RESPONSE_META_KEY]["success"] is True
        assert result["_meta"][NEVERMINED_CREDITS_META_KEY]["planId"] == "plan-123"

    @pytest.mark.asyncio
    async def test_missing_plan_id_raises_misconfiguration(self):
        # No planId anywhere (config or per-tool) -> Misconfiguration "missing planId".
        decorator = _make_decorator(_settlement(success=True))
        decorator.config = {"planId": "", "agentId": "agent-9", "serverName": "srv"}

        def handler(args, extra, ctx):
            return {"content": [{"type": "text", "text": "ok"}]}

        protected = decorator.protect(handler, {"name": "premium", "kind": "tool"})
        with pytest.raises(Exception) as exc_info:
            await protected({"q": "x"}, {"requestInfo": {"headers": {}}})
        assert "missing planId" in str(exc_info.value)
