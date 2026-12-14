"""
FastAPI middleware for Nevermined payment protection using the x402 protocol.

This middleware provides a simple way to protect FastAPI routes with
Nevermined payment verification and settlement.

## x402 HTTP Transport Headers

Following the x402 spec (https://github.com/coinbase/x402/blob/main/specs/transports-v2/http.md):

- **Client -> Server**: `payment-signature` header with base64-encoded token
- **Server -> Client (402)**: `payment-required` header with base64-encoded PaymentRequired
- **Server -> Client (success)**: `payment-response` header with settlement receipt

Example usage:
    ```python
    from fastapi import FastAPI, Request
    from payments_py import Payments, PaymentOptions
    from payments_py.x402.fastapi import payment_middleware, X402_HEADERS

    app = FastAPI()
    payments = Payments.get_instance(
        PaymentOptions(nvm_api_key="...", environment="sandbox")
    )

    # Protect routes with payment middleware
    app.add_middleware(
        PaymentMiddleware,
        payments=payments,
        routes={
            "POST /ask": {"plan_id": "123", "credits": 1},
            "POST /generate": {"plan_id": "123", "credits": 5},
        }
    )

    # Route handlers - no payment logic needed!
    @app.post("/ask")
    async def ask(request: Request):
        # Access payment context if needed
        payment_context = request.state.payment_context
        return {"answer": "..."}
    ```

Example client usage:
    ```python
    import httpx
    from payments_py.x402.fastapi import X402_HEADERS

    token = await payments.x402.get_x402_access_token(plan_id)

    response = httpx.post(
        "http://localhost:8000/ask",
        headers={
            "Content-Type": "application/json",
            X402_HEADERS["PAYMENT_SIGNATURE"]: token.access_token,
        },
        json={"query": "Hello!"},
    )
    ```
"""

import asyncio
import base64
import inspect
import json
import logging
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional, Union

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from payments_py.common.payments_error import PaymentsError
from payments_py.x402.fastapi.mpp_flow import MppFlow
from payments_py.x402.fastapi.mpp_support import (
    extract_credential,
    resolve_mpp_option,
)
from payments_py.x402.errors import is_access_token_already_used
from payments_py.x402.helpers import build_payment_required
from payments_py.x402.resolve_scheme import resolve_network, resolve_scheme
from payments_py.x402.routing import compile_routes, match_route, request_paths
from payments_py.x402.types import (
    CreditsCallable,
    PaymentContext,
    RouteConfig,
    VerifyResponse,
    X402PaymentRequired,
)

logger = logging.getLogger("payments_py.x402.fastapi.middleware")

# x402 HTTP Transport header names (v2 spec)
# @see https://github.com/coinbase/x402/blob/main/specs/transports-v2/http.md
X402_HEADERS = {
    # Client sends payment token in this header
    "PAYMENT_SIGNATURE": "payment-signature",
    # Server sends PaymentRequired in this header (base64-encoded)
    "PAYMENT_REQUIRED": "payment-required",
    # Server sends settlement receipt in this header (base64-encoded)
    "PAYMENT_RESPONSE": "payment-response",
}


# Type for hook callbacks
BeforeVerifyHook = Callable[[Request, X402PaymentRequired], Awaitable[None]]
AfterVerifyHook = Callable[[Request, VerifyResponse], Awaitable[None]]
AfterSettleHook = Callable[[Request, int, Any], Awaitable[None]]
PaymentErrorHook = Callable[[Exception, Request], Awaitable[Optional[Response]]]


@dataclass
class PaymentMiddlewareOptions:
    """Options for the payment middleware."""

    # Header name(s) to check for the x402 access token
    # Default: "payment-signature" (x402 v2 compliant)
    token_header: Union[str, list] = field(
        default_factory=lambda: [X402_HEADERS["PAYMENT_SIGNATURE"]]
    )
    # Hook called before verification
    on_before_verify: Optional[BeforeVerifyHook] = None
    # Hook called after successful verification
    on_after_verify: Optional[AfterVerifyHook] = None
    # Hook called after successful settlement. For a streamed response it runs
    # before the body is produced: do not record delivery from it, and do not
    # release anything the body still uses.
    on_after_settle: Optional[AfterSettleHook] = None
    # Custom error handler for payment failures
    on_payment_error: Optional[PaymentErrorHook] = None


def _extract_token(request: Request, header_names: Union[str, list]) -> Optional[str]:
    """Extract the x402 access token from the request headers."""
    headers = [header_names] if isinstance(header_names, str) else header_names

    for header_name in headers:
        header_value = request.headers.get(header_name.lower())
        if header_value and isinstance(header_value, str):
            return header_value

    return None


async def _resolve_credits(
    credits: Union[int, CreditsCallable], request: Request
) -> int:
    """
    Resolve credits value - handles both static int and callable (sync/async).
    """
    if isinstance(credits, int):
        return credits

    # It's a callable - check if it's async or sync
    result = credits(request)
    if inspect.isawaitable(result):
        return await result
    return result


def _own_headers(
    call_next: Callable[[Request], Awaitable[Response]],
) -> Callable[[Request], Awaitable[Response]]:
    """Give each ``call_next`` response a header list of its own.

    The receipt is written onto the response ``call_next`` returns, but that
    response's ``raw_headers`` is the handler's own list, passed by reference
    through the ASGI start message. Written in place, one buyer's receipt would
    reach the next request served from a Response the handler reuses (a cached
    or module-level one). ASGI also allows a tuple there, which cannot be
    appended to.
    """

    async def call_next_owning_headers(request: Request) -> Response:
        response = await call_next(request)
        response.raw_headers = list(response.raw_headers)
        return response

    return call_next_owning_headers


def _send_payment_required(
    payment_required: X402PaymentRequired, message: str
) -> JSONResponse:
    """Helper to send a 402 Payment Required response with proper x402 headers."""
    # Base64 encode the PaymentRequired object for the header (per x402 spec)
    payment_required_json = payment_required.model_dump_json(by_alias=True)
    payment_required_base64 = base64.b64encode(payment_required_json.encode()).decode()

    return JSONResponse(
        status_code=402,
        content={"error": "Payment Required", "message": message},
        headers={X402_HEADERS["PAYMENT_REQUIRED"]: payment_required_base64},
    )


class PaymentMiddleware(BaseHTTPMiddleware):
    """
    FastAPI middleware that protects routes with Nevermined payments.

    The middleware:
    1. Checks if the request matches a protected route
    2. Extracts the x402 token from headers
    3. Verifies the subscriber has sufficient credits
    4. Lets the route handler execute
    5. Settles (burns) the credits after successful response
    """

    def __init__(
        self,
        app: Any,
        payments: Any,  # Payments instance
        routes: Dict[str, Union[RouteConfig, dict]],
        options: Optional[PaymentMiddlewareOptions] = None,
    ):
        super().__init__(app)
        self.payments = payments
        # Convert dict configs to RouteConfig objects
        configs: Dict[str, RouteConfig] = {}
        for key, value in routes.items():
            if isinstance(value, RouteConfig):
                configs[key] = value
            else:
                configs[key] = RouteConfig(**value)
            # Validate the nested `mpp` option HERE rather than on the first
            # request, so a typo behaves like a typo in the outer route dict:
            # `RouteConfig(**value)` above already raises at startup for an
            # unknown key, and the one thing that used to accept anything
            # silently is what turns body binding off.
            resolve_mpp_option(configs[key].mpp)
        # Same for the keys: one the matcher would get wrong used to leave its
        # route unpaid without a word (#341). The gate reads only the compiled
        # keys, so `routes` is read-only: a key added later would be ignored.
        self._compiled_routes = compile_routes(configs)
        self.routes: Mapping[str, RouteConfig] = MappingProxyType(configs)
        self.options = options or PaymentMiddlewareOptions()

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """Process the request through the payment middleware."""
        # Check if this route requires payment
        method = request.method.upper()
        # From the scope, not `request.url`: see `request_paths`.
        path = request.scope["path"]

        route_config = match_route(
            method, request_paths(request), self._compiled_routes
        )
        if not route_config:
            # Route not protected - pass through
            return await call_next(request)
        call_next = _own_headers(call_next)

        # Resolve scheme and network (auto-detect from plan metadata if not explicit)
        resolved_scheme = resolve_scheme(
            self.payments, route_config.plan_id, route_config.scheme
        )
        resolved_network = resolve_network(
            self.payments, route_config.plan_id, route_config.network
        )

        # Build payment required object
        payment_required = build_payment_required(
            plan_id=route_config.plan_id,
            endpoint=path,
            agent_id=route_config.agent_id,
            http_verb=method,
            network=resolved_network,
            description=route_config.description,
            mime_type=route_config.mime_type,
            scheme=resolved_scheme,
            environment=getattr(self.payments, "environment_name", None),
        )

        # Extract token from headers
        token = _extract_token(request, self.options.token_header)

        # The 402 an MPP-enabled route sends advertises both a WWW-Authenticate
        # challenge and the x402 payment-required header, so both protocols must
        # be payable, not just the one that minted the 402. An MPP credential
        # always takes the MPP path; with no MPP credential but an x402 token
        # present, fall through to the x402 flow below unchanged. With neither
        # present, the MPP path still runs so the 402 keeps advertising both.
        mpp_option = resolve_mpp_option(route_config.mpp)
        if mpp_option.enabled and (extract_credential(request) or not token):
            return await MppFlow(
                request=request,
                payments=self.payments,
                route_config=route_config,
                payment_required=payment_required,
                bind_body=mpp_option.bind_body,
                options=self.options,
            ).run(call_next)
        if not token:
            error = Exception("Payment required: missing x402 access token")
            if self.options.on_payment_error:
                custom_response = await self.options.on_payment_error(error, request)
                if custom_response:
                    return custom_response
            return _send_payment_required(
                payment_required,
                f"Missing x402 payment token. Send token in {X402_HEADERS['PAYMENT_SIGNATURE']} header.",
            )

        # Verify phase. Failures here are payment-level - return 402.
        # Agent failures (in call_next below) are deliberately NOT caught
        # here so they propagate to Starlette's exception handler as 5xx
        # as intended. Backported from the Sprint 3 langsmith middleware
        # fix - the previous outer try/except covered call_next too and
        # silently converted agent exceptions to 402.
        try:
            # Calculate credits (supports both static and dynamic)
            credits_to_charge = await _resolve_credits(route_config.credits, request)

            # Hook: before verification
            if self.options.on_before_verify:
                await self.options.on_before_verify(request, payment_required)

            # Verify permissions
            verification = self.payments.facilitator.verify_permissions(
                payment_required=payment_required,
                x402_access_token=token,
                max_amount=str(credits_to_charge),
            )
        except Exception as error:
            if self.options.on_payment_error:
                custom_response = await self.options.on_payment_error(error, request)
                if custom_response:
                    return custom_response
            return _send_payment_required(
                payment_required,
                str(error) if str(error) else "Payment verification failed",
            )

        if not verification.is_valid:
            error = Exception(
                verification.invalid_reason or "Payment verification failed"
            )
            if self.options.on_payment_error:
                custom_response = await self.options.on_payment_error(error, request)
                if custom_response:
                    return custom_response
            return _send_payment_required(
                payment_required,
                verification.invalid_reason or "Insufficient credits or invalid token",
            )

        # Hook: after verification
        if self.options.on_after_verify:
            await self.options.on_after_verify(request, verification)

        # Store payment context for settlement and route handler access
        payment_context = PaymentContext(
            token=token,
            payment_required=payment_required,
            credits_to_settle=credits_to_charge,
            verified=True,
            agent_request_id=verification.agent_request_id,
            agent_request=verification.agent_request,
        )
        request.state.payment_context = payment_context

        # Agent runs here. Exceptions propagate naturally to Starlette as
        # 5xx - the buyer is not charged for failed runs (we skip settle
        # on non-2xx below).
        response = await call_next(request)

        # Only settle if response is successful (2xx).
        if not 200 <= response.status_code < 300:
            return response

        # Settle before dispatch sends response headers. A deterministic
        # refusal withholds the body; an unknown outcome preserves delivery
        # because a payment may already have completed.
        #
        # The try is narrowed to the settle call alone. Everything after it —
        # attaching the receipt, the on_after_settle hook — runs when settlement
        # has ALREADY SUCCEEDED, so a failure there must never reach the
        # spent-token branch below: that branch withholds the body, and
        # withholding after a successful burn charges the buyer and gives them
        # nothing. `on_after_settle` raising AccessTokenAlreadyUsedError is not
        # hypothetical for an agent that pays a downstream service from that hook.
        try:
            settlement = self.payments.facilitator.settle_permissions(
                payment_required=payment_required,
                x402_access_token=token,
                max_amount=str(credits_to_charge),
                agent_request_id=payment_context.agent_request_id,
            )
        except Exception as settle_error:
            # Discriminated by wire CODE, not by class. `self.payments` is
            # caller-supplied, so a BCK.X402.0059 raised by a second copy of
            # this package — or rebuilt across a process or serialization
            # boundary — arrives as a plain PaymentsError and would otherwise
            # fall through to the "serve it anyway" branch, handing over the
            # body for free. That is the exact case
            # `is_access_token_already_used` was written for.
            if is_access_token_already_used(settle_error):
                payment_context.credits_to_settle = 0
                # A SPENT v3 token is not a settle failure — it is an unpaid
                # request, and it must not be served.
                #
                # The backend spends a v3 nonce at SETTLE only; verify() never
                # consults the replay store, deliberately, because verify is a
                # dry run a seller may legitimately repeat. So a replayed v3
                # token passes verification, the handler runs, and the seller
                # only learns the token was spent here — after the work is done.
                # Returning the generated body (as the transient branch does)
                # would hand out the agent's output for free, repeatable without
                # limit: mint one v3 token, settle it once, replay it forever.
                # v2 could not do this, because settle always burned.
                #
                # So this branch overrides the "the agent already delivered the
                # value" rule. That rule is right for a TRANSIENT failure, where
                # the buyer is not at fault and the seller can reconcile later;
                # it is wrong here, where the failure is deterministic, the
                # buyer's own doing, and recurs on every replay.
                logger.error(
                    "x402 settlement refused: the access token was already "
                    "spent (BCK.X402.0059) — the response is withheld to avoid "
                    "serving a replayed token for free: %s",
                    settle_error,
                )
                # Through the hook like every other 402 in this middleware: a
                # seller who wired it for metrics or a custom body must not be
                # skipped on the one 402 that means "work delivered, unpaid" —
                # the signal that someone is replaying tokens against them.
                if self.options.on_payment_error:
                    try:
                        custom_response = await self.options.on_payment_error(
                            settle_error, request
                        )
                        if custom_response:
                            return custom_response
                    except Exception as hook_error:
                        logger.error(
                            "x402 settlement error hook failed: %s", hook_error
                        )
                return _send_payment_required(
                    payment_required,
                    "This x402 access token was already used. A v3 token is "
                    "single-use and is consumed by its first settle — mint a "
                    "new access token for each paid request.",
                )

            status = getattr(settle_error, "http_status", None)
            refused = (
                isinstance(status, int)
                and 400 <= status < 500
                and status not in (408, 425, 429)
            )
            if refused:
                payment_context.credits_to_settle = 0
                logger.error("x402 settlement failed: %s", settle_error)
            else:
                logger.warning(
                    "x402 settlement outcome unknown (payment may have completed): %s",
                    settle_error,
                )
            if self.options.on_payment_error:
                try:
                    custom_response = await self.options.on_payment_error(
                        settle_error, request
                    )
                    if refused and custom_response:
                        return custom_response
                except Exception as hook_error:
                    logger.error("x402 settlement error hook failed: %s", hook_error)
            if refused:
                return _send_payment_required(
                    payment_required,
                    "Payment settlement failed. The protected response was withheld.",
                )
            return response

        if settlement.success is not True:
            payment_context.credits_to_settle = 0
            denial_error = PaymentsError.payment_required(
                settlement.error_reason or "Payment settlement failed"
            )
            logger.error("x402 settlement failed: %s", denial_error)
            if self.options.on_payment_error:
                try:
                    custom_response = await self.options.on_payment_error(
                        denial_error, request
                    )
                    if custom_response:
                        return custom_response
                except Exception as hook_error:
                    logger.error("x402 settlement error hook failed: %s", hook_error)
            return _send_payment_required(
                payment_required,
                "Payment settlement failed. The protected response was withheld.",
            )

        # Settlement succeeded past this point, so the buyer has PAID. Nothing
        # below may withhold the body, whatever it raises.
        #
        # The receipt goes on `response` itself, whose header list is its own
        # (`_own_headers`): BaseHTTPMiddleware sends nothing until dispatch
        # returns, so the headers are still editable, and the body streams
        # through untouched — never read into memory here (#339).
        try:
            # Add settlement response header (base64-encoded per x402 spec)
            settlement_json = settlement.model_dump_json(by_alias=True)
            response.headers[X402_HEADERS["PAYMENT_RESPONSE"]] = base64.b64encode(
                settlement_json.encode()
            ).decode()
        except Exception as receipt_error:
            # The burn committed, so the buyer is owed the answer even without
            # its receipt, and the seller's on_after_settle record still runs.
            logger.error(
                "x402 settled but the receipt header could not be attached "
                "(agent_request_id=%s, path=%s): %s",
                payment_context.agent_request_id,
                path,
                receipt_error,
            )

        # Hook: after settlement. Observational, and deliberately outside the
        # receipt `try`: a hook that raises must not cost the buyer the answer
        # they already paid for. In particular it must never reach the
        # spent-token branch above — for an agent that pays a downstream service
        # from this hook, AccessTokenAlreadyUsedError here is plausible, and
        # withholding then would charge the buyer and hand them nothing.
        #
        # For a streamed response this runs before the body is produced, so it
        # must not record delivery or release anything the body still uses.
        if self.options.on_after_settle:
            try:
                await self.options.on_after_settle(
                    request, credits_to_charge, settlement
                )
            except Exception as hook_error:
                logger.error(
                    "x402 on_after_settle hook failed after a successful burn: " "%s",
                    hook_error,
                )

        return response


def payment_middleware(
    payments: Any,  # Payments instance
    routes: Dict[str, Union[RouteConfig, dict]],
    options: Optional[PaymentMiddlewareOptions] = None,
) -> Callable:
    """
    Create a FastAPI middleware factory function for payment protection.

    This is an alternative to directly using PaymentMiddleware with app.add_middleware().

    Example:
        ```python
        from payments_py.x402.fastapi import payment_middleware

        middleware = payment_middleware(
            payments,
            {
                "POST /ask": {"plan_id": "123", "credits": 1},
            }
        )

        # Use with Starlette/FastAPI
        app.add_middleware(middleware)
        ```

    Args:
        payments: The Payments instance
        routes: Map of routes to protect: {"METHOD /path": {"plan_id", "credits"}}.
            The path is the full path the app serves the route at, router
            prefixes included, with parameters as in FastAPI
            ("/users/{user_id}", "/files/{file_path:path}") or as
            "/users/:user_id". A key the matcher would get wrong raises
            ValueError when this function is called.
        options: Optional middleware configuration

    Returns:
        A middleware class that can be added to FastAPI
    """

    # Build it once here, so a rejected route key or config raises when this
    # factory is called (import time), not on the app's first ASGI event.
    PaymentMiddleware(None, payments=payments, routes=routes, options=options)

    class ConfiguredPaymentMiddleware(PaymentMiddleware):
        def __init__(self, app: Any):
            super().__init__(app, payments=payments, routes=routes, options=options)

    return ConfiguredPaymentMiddleware
