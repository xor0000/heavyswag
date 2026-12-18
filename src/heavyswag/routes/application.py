from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
    Sequence,
)
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from functools import partial
from typing import (
    Any,
)

from heavyswag._internal._dto import dto_type as _dto_type
from heavyswag._internal._dto import output_dto_type, validate_dto_aliases
from heavyswag._internal._serializer import Serializer
from heavyswag.constants import HttpMethod
from heavyswag.doc.models import DocApp
from heavyswag.middlewares.base import (
    CallNext,
    Middleware,
    RequestContext,
    build_middlewares,
)
from heavyswag.middlewares.setups.cors import CORSMiddleware
from heavyswag.middlewares.setups.err_handler import (
    ErrorHandler,
    ErrorHandlingMiddleware,
)
from heavyswag.middlewares.setups.request_logging import LoggingMiddleware
from heavyswag.routes.radix_tree import CompressedRadixTree, collect_routes
from heavyswag.routes.router import HeavyRouter
from heavyswag.specify.controller import DependencyResolver
from heavyswag.specify.request import Request
from heavyswag.specify.response import Response

type Message = dict[str, Any]
type Scope = dict[str, Any]
type Receive = Callable[[], Awaitable[Message]]
type Send = Callable[[Message], Awaitable[None]]

type Lifespan = Callable[
    ["HeavySwag"],
    AbstractAsyncContextManager[Mapping[str, Any] | None],
]


@asynccontextmanager
async def _noop_lifespan(app: "HeavySwag") -> AsyncIterator[None]:  # noqa: ARG001
    yield None


class HeavySwag:
    __slots__ = (
        "di_resolver",
        "doc",
        "err_handler",
        "lifespan",
        "main_router",
        "middlewares",
    )

    def __init__(  # noqa: PLR0913
        self,
        main_router: HeavyRouter,
        err_handler: ErrorHandler | None = None,
        middlewares: Sequence[Middleware | type[Middleware]] = (),
        lifespan: Lifespan | None = None,
        doc: DocApp | None = None,
        di_resolver: DependencyResolver | None = None,
    ) -> None:
        self.main_router = main_router
        self.err_handler = err_handler or ErrorHandler()
        self.middlewares = middlewares
        self.lifespan: Lifespan = lifespan or _noop_lifespan
        self.doc = doc
        self.di_resolver = di_resolver


_OUTER_MIDDLEWARES = (
    CORSMiddleware,
    ErrorHandlingMiddleware,
    LoggingMiddleware,
)


class _RequestScopeMiddleware:
    __slots__ = ("_di_resolver",)

    def __init__(self, di_resolver: DependencyResolver) -> None:
        self._di_resolver = di_resolver

    async def __call__(
        self,
        call_next: CallNext,
        context: RequestContext,
    ) -> Response[Any]:
        async with self._di_resolver.request_scope(context.request):
            return await call_next(context)


class _HS_Server:  # noqa: N801
    __slots__ = (
        "_call_next",
        "_handlers",
        "_lifespan",
        "_routes",
    )

    def __init__(self, app_: HeavySwag) -> None:
        self._routes = CompressedRadixTree(main_router=app_.main_router)
        self._handlers = _wrap_controllers(app_.main_router, app_.di_resolver)
        self._lifespan = partial(app_.lifespan, app_)
        self._call_next = build_middlewares(
            self._assemble_middlewares(
                app_.err_handler,
                _build_middleware_instances(
                    app_.middlewares, app_.di_resolver
                ),
                app_.di_resolver,
            ),
            self._dispatch,
        )

    def _assemble_middlewares(
        self,
        err_handler: ErrorHandler,
        middlewares: Sequence[Middleware],
        di_resolver: DependencyResolver | None = None,
    ) -> list[Middleware]:
        # CORS is always the outermost layer — a custom one included —
        # so a response built by `ErrorHandlingMiddleware` gets the CORS
        # headers too. Further in, an exception would skip CORS on its
        # way out, and the browser would drop the error response.
        cors = [m for m in middlewares if isinstance(m, CORSMiddleware)]
        assembled: list[Middleware] = [*cors] or [CORSMiddleware()]

        if not any(
            isinstance(m, ErrorHandlingMiddleware) for m in middlewares
        ):
            assembled.append(ErrorHandlingMiddleware(err_handler))

        if not any(isinstance(m, LoggingMiddleware) for m in middlewares):
            assembled.append(LoggingMiddleware())

        assembled.extend(
            m for m in middlewares if not isinstance(m, CORSMiddleware)
        )

        if di_resolver is not None:
            position = max(
                (
                    index + 1
                    for index, middleware in enumerate(assembled)
                    if isinstance(middleware, _OUTER_MIDDLEWARES)
                ),
                default=0,
            )
            assembled.insert(position, _RequestScopeMiddleware(di_resolver))

        return assembled

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        if scope["type"] == "http":
            await self._handle_http(scope, receive, send)
            return

        if scope["type"] == "lifespan":
            await self._handle_lifespan(receive, send)
            return

    async def _handle_lifespan(
        self,
        receive: Receive,
        send: Send,
    ) -> None:
        context_manager = self._lifespan()

        message = await receive()
        if message["type"] != "lifespan.startup":
            msg = f"Expected 'lifespan.startup', got {message['type']!r}."
            raise RuntimeError(msg)

        try:
            await context_manager.__aenter__()
        except Exception as exc:  # noqa: BLE001
            await send(
                {"type": "lifespan.startup.failed", "message": str(exc)}
            )
            return

        await send({"type": "lifespan.startup.complete"})

        message = await receive()
        if message["type"] != "lifespan.shutdown":
            msg = f"Expected 'lifespan.shutdown', got {message['type']!r}."
            raise RuntimeError(msg)

        try:
            await context_manager.__aexit__(None, None, None)
        except Exception as exc:  # noqa: BLE001
            await send(
                {"type": "lifespan.shutdown.failed", "message": str(exc)}
            )
            return

        await send({"type": "lifespan.shutdown.complete"})

    async def _handle_http(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        serializer = Serializer(_reconstruct_head(scope))

        try:
            context = self._build_context(serializer)
        except KeyError:
            await self._send_response(
                send, serializer, self._bad_method_response()
            )
            return

        await self._load_body(serializer, receive)

        response = await self._call_next(context)
        await self._send_response(send, serializer, response)

    async def _load_body(
        self,
        serializer: Serializer,
        receive: Receive,
    ) -> None:
        more_body = True
        while more_body:
            message = await receive()
            serializer.append_body(message.get("body", b""))
            more_body = message.get("more_body", False)

    def _build_context(self, serializer: Serializer) -> RequestContext:
        preambule = serializer.serialize_preambule()
        request = serializer.serialize_request()

        return RequestContext(
            preambule=preambule,
            request=request,
            serializer=serializer,
        )

    async def _dispatch(self, context: RequestContext) -> Response[Any]:
        if not isinstance(context.preambule.method, HttpMethod):
            return self._not_found_response()

        matched = self._routes.search(
            context.preambule.method, context.preambule.url
        )
        if matched is None:
            return self._not_found_response()

        controller = matched.route.controller
        dto_type = _dto_type(controller)
        query_params = context.serializer.parse_query(context.preambule.query)
        dto = context.serializer.serialize_dto(
            dto_type, matched.params, query_params
        )

        handler = self._handlers.get(controller, controller)
        result = await handler(context.request, dto)

        return context.serializer.wrap_response(result)

    async def _send_response(
        self,
        send: Send,
        serializer: Serializer,
        response: Response[Any],
    ) -> None:
        headers, body = serializer.render(response)

        await send(
            {
                "type": "http.response.start",
                "status": response.status_code,
                "headers": headers,
            }
        )
        await send({"type": "http.response.body", "body": body})

    def _not_found_response(self) -> Response[str]:
        response: Response[str] = Response(status_code=404)
        response.content = "Not Found"
        return response

    def _bad_method_response(self) -> Response[str]:
        response: Response[str] = Response(status_code=400)
        response.content = "Unknown HTTP method"
        return response


def _build_middleware_instances(
    middlewares: Sequence[Middleware | type[Middleware]],
    di_resolver: DependencyResolver | None,
) -> list[Middleware]:
    return [
        _build_middleware_instance(middleware, di_resolver)
        for middleware in middlewares
    ]


def _build_middleware_instance(
    middleware: Middleware | type[Middleware],
    di_resolver: DependencyResolver | None,
) -> Middleware:
    if not isinstance(middleware, type):
        return middleware
    if di_resolver is None:
        return middleware()
    return di_resolver.wrap_middleware(middleware)


def _wrap_controllers(
    main_router: HeavyRouter,
    di_resolver: DependencyResolver | None,
) -> dict[Any, Callable[[Request, Any], Awaitable[Any]]]:
    """Each registered controller mapped to what `_dispatch` actually
    calls — built once, at startup, so a DI wrapper never runs per
    request. The radix tree keeps the original controller: its hints
    are what the DTO is built from.
    """
    if di_resolver is None:
        return {}

    return {
        entry.route.controller: di_resolver.wrap_controller(
            entry.route.controller
        )
        for entry in collect_routes(main_router)
    }


def _reconstruct_head(scope: Scope) -> bytes:
    """Rebuild the HTTP/1.1 preambule + header block that
    `Serializer` expects, from the already-parsed ASGI scope, so
    method/url/header/cookie parsing has exactly one implementation.

    `Cookie` is re-capitalized because ASGI mandates lowercase
    header names, while `Serializer` matches that one header name
    case-sensitively (mirroring real HTTP/1.1 wire traffic).

    ASGI keeps the query string separate from `path` (`query_string`,
    raw bytes) — it has to be reattached here, otherwise it never
    reaches `serialize_preambule`'s `"?"` split and every `Query[X]`
    field silently looks empty.
    """
    target = scope["path"]
    query_string = scope.get("query_string", b"")
    if query_string:
        target = f"{target}?{query_string.decode('latin-1')}"

    request_line = f"{scope['method']} {target} HTTP/1.1\r\n"
    lines = [request_line.encode("latin-1")]

    for name, value in scope["headers"]:
        header_name = b"Cookie" if name == b"cookie" else name
        lines.append(header_name + b": " + value + b"\r\n")

    lines.append(b"\r\n")
    return b"".join(lines)


def run_app(app: HeavySwag) -> _HS_Server:
    """Application initialization and startup"""
    # OpenAPI also constructs a route tree, before the app is started.
    for entry in collect_routes(app.main_router):
        controller = entry.route.controller
        validate_dto_aliases(_dto_type(controller), request=True)
        validate_dto_aliases(output_dto_type(controller))
    validate_dto_aliases(app.err_handler.schema_type)
    return _HS_Server(app_=app)
