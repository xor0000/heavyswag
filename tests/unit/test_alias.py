import json
from http import HTTPStatus
from pathlib import Path
from typing import Annotated, NamedTuple, cast

import pytest

from heavyswag import HeavyRouter, HeavySwag, run_app, run_test
from heavyswag.doc import (
    DocController,
    DocField,
    DocTag,
    build_openapi,
    generate_docs_html,
    generate_swagger_file,
)
from heavyswag.errors import (
    RouteTreeError,
    SerializationError,
    ValidationError,
)
from heavyswag.middlewares.setups.err_handler import ErrorHandler
from heavyswag.routes.radix_tree import CompressedRadixTree
from heavyswag.specify import Alias, Body, Query, Request, Response
from heavyswag.validation import StrField


class UserRequest(NamedTuple):
    value: Annotated[str, Alias("UserInput")]


class SystemResponse(NamedTuple):
    value: Annotated[str, Alias("system_output")]


def _app() -> HeavySwag:
    router = HeavyRouter("/")

    @router.get("/")
    async def controller(_: Request, dto: UserRequest) -> SystemResponse:
        return SystemResponse(dto.value)

    return HeavySwag(router)


@pytest.mark.asyncio
async def test_request_reads_alias_and_response_only_returns_alias() -> None:
    async with run_test(_app()) as client:
        response = await client.request("GET", "/", json={"UserInput": "ok"})

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {"system_output": "ok"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"value": "wrong"},
        {"UserInput": "ok", "value": "extra"},
        {"userinput": "wrong case"},
    ],
)
async def test_request_rejects_non_alias_keys(body: dict[str, str]) -> None:
    async with run_test(_app()) as client:
        response = await client.request("GET", "/", json=body)

    assert response.status_code == HTTPStatus.BAD_REQUEST


@pytest.mark.asyncio
async def test_required_aliased_field_rejects_null() -> None:
    async with run_test(_app()) as client:
        response = await client.request("GET", "/", json={"UserInput": None})

    assert response.status_code == HTTPStatus.BAD_REQUEST


@pytest.mark.asyncio
async def test_missing_and_extra_keys_report_the_json_names() -> None:
    class ErrorBody(NamedTuple):
        message: Annotated[str, Alias("errorMessage")]

    def schema(exc: Exception, _: int, __: str) -> ErrorBody:
        assert isinstance(exc, SerializationError)
        return ErrorBody(str(exc))

    app = _app()
    app.err_handler = ErrorHandler(schema=schema)
    async with run_test(app) as client:
        missing = await client.request("GET", "/", json={"value": "wrong"})
        extra = await client.request(
            "GET", "/", json={"UserInput": "ok", "value": "extra"}
        )

    assert missing.json() == {
        "errorMessage": "Missing field 'UserInput' for UserRequest."
    }
    assert extra.json() == {
        "errorMessage": "Unknown body field(s) 'value' for UserRequest."
    }


def test_openapi_uses_aliases_for_properties_and_required_keys() -> None:
    spec = build_openapi(_app())
    operation = spec["paths"]["/"]["get"]
    assert "parameters" not in operation
    body = operation["requestBody"]["content"]["application/json"]["schema"]
    output = spec["components"]["schemas"]["SystemResponse"]
    assert body["properties"] == {"UserInput": {"type": "string"}}
    assert body["required"] == ["UserInput"]
    assert output["properties"] == {"system_output": {"type": "string"}}
    assert output["required"] == ["system_output"]


def test_aliases_with_validation_and_documentation(tmp_path: Path) -> None:
    class Input(NamedTuple):
        value: Annotated[
            str,
            Alias("UserInput"),
            StrField(min_len=2),
            DocField(example="ok"),
        ]

    class Output(NamedTuple):
        value: Annotated[
            str, DocField(description="Result"), Alias("result-key")
        ]

    router = HeavyRouter("/")

    @router.post("/", doc=DocController(tags=[DocTag("Users")]))
    async def echo(_: Request, dto: Input) -> Output:
        return Output(dto.value)

    app = HeavySwag(router)
    swagger = tmp_path / "swagger.json"
    generate_swagger_file(app, swagger)
    spec = json.loads(swagger.read_text(encoding="utf-8"))
    operation = spec["paths"]["/"]["post"]
    body = operation["requestBody"]["content"]["application/json"]["schema"]
    assert operation["tags"] == ["Users"]
    assert body["properties"] == {
        "UserInput": {"type": "string", "minLength": 2, "examples": ["ok"]}
    }
    assert spec["components"]["schemas"]["Output"]["properties"] == {
        "result-key": {"type": "string", "description": "Result"}
    }

    page = tmp_path / "docs.html"
    generate_docs_html(app, page)
    data = page.read_text(encoding="utf-8").split('id="hs-data">', 1)[1]
    assert json.loads(data.split("</script>", 1)[0])["spec"] == spec


@pytest.mark.asyncio
async def test_nested_aliases_and_explicit_body() -> None:
    class Item(NamedTuple):
        value: Annotated[str | None, Alias("имя-поля")]
        quantity: int

    class Envelope(NamedTuple):
        items: Annotated[Body[list[Item]], Alias("1.items")]

    router = HeavyRouter("/")

    @router.post("/")
    async def echo(_: Request, dto: Envelope) -> Response[Envelope]:
        return Response(content=dto)

    async with run_test(HeavySwag(router)) as client:
        body = {"1.items": [{"имя-поля": None, "quantity": 1}]}
        response = await client.post("/", json=body)
        assert response.json() == body
        for item in (
            {"value": "x", "quantity": 1},
            {"имя-поля": None, "quantity": 1, "other": "x"},
            {"имя-поля": None, "quantity": None},
            {"quantity": 1},
        ):
            invalid = {"1.items": [item]}
            response = await client.post("/", json=invalid)
            assert response.status_code == HTTPStatus.BAD_REQUEST


@pytest.mark.asyncio
async def test_aliased_dtos_in_nested_arrays() -> None:
    class Matrix(NamedTuple):
        rows: Annotated[list[list[UserRequest]], Alias("data")]

    router = HeavyRouter("/")

    @router.post("/")
    async def echo(_: Request, dto: Matrix) -> SystemResponse:
        return SystemResponse(dto.rows[0][0].value)

    async with run_test(HeavySwag(router)) as client:
        response = await client.post(
            "/", json={"data": [[{"UserInput": "ok"}]]}
        )
        assert response.json() == {"system_output": "ok"}
        response = await client.post(
            "/", json={"data": [[{"value": "wrong"}]]}
        )
        assert response.status_code == HTTPStatus.BAD_REQUEST


@pytest.mark.asyncio
async def test_alias_preserves_validation_and_separate_query_keys() -> None:
    class Item(NamedTuple):
        value: Annotated[str, Alias("text"), StrField(min_len=2)]

    class Input(NamedTuple):
        name: Query[str]
        items: Annotated[Body[list[Item]], Alias("name")]

    router = HeavyRouter("/")

    @router.post("/")
    async def echo(_: Request, dto: Input) -> str:
        return f"{dto.name}{dto.items[0].value}"

    async with run_test(HeavySwag(router)) as client:
        response = await client.post(
            "/?name=a", json={"name": [{"text": "bc"}]}
        )
        assert response.text == "abc"
        response = await client.post(
            "/?name=a", json={"name": [{"text": "b"}]}
        )
        assert response.status_code == HTTPStatus.BAD_REQUEST


def _assert_invalid_alias(app: HeavySwag, match: str, tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match=match):
        run_app(app)
    with pytest.raises(ValidationError, match=match):
        build_openapi(app)
    with pytest.raises(ValidationError, match=match):
        generate_docs_html(app, tmp_path / "docs.html")
    with pytest.raises(ValidationError, match=match):
        generate_swagger_file(app, tmp_path / "swagger.json")
    assert not (tmp_path / "docs.html").exists()
    assert not (tmp_path / "swagger.json").exists()


@pytest.mark.parametrize("value", [None, 42, [], "", "   ", "a\nb"])
def test_invalid_request_alias(value: object, tmp_path: Path) -> None:
    class Input(NamedTuple):
        field: Annotated[str, Alias(cast("str", value))]

    router = HeavyRouter("/")

    @router.post("/")
    async def echo(_: Request, dto: Input) -> str:
        return dto.field

    app = HeavySwag(router)
    with pytest.raises(ValidationError, match=r"Input.*field.*Alias"):
        CompressedRadixTree(router)
    _assert_invalid_alias(app, r"Input.*field.*Alias", tmp_path)


def test_invalid_nested_response_alias(tmp_path: Path) -> None:
    class Invalid(NamedTuple):
        field: Annotated[int, Alias("")]

    router = HeavyRouter("/")

    @router.post("/")
    async def echo(_: Request, __: UserRequest) -> Response[list[Invalid]]:
        return Response(content=[])

    app = HeavySwag(router)
    with pytest.raises(ValidationError, match=r"Invalid.*field.*Alias"):
        CompressedRadixTree(router)
    _assert_invalid_alias(app, r"Invalid.*field.*Alias", tmp_path)


def test_alias_cannot_shadow_another_response_key() -> None:
    class Output(NamedTuple):
        value: Annotated[str, Alias("other")]
        other: str

    router = HeavyRouter("/")

    @router.post("/")
    async def echo(_: Request, dto: UserRequest) -> Output:
        return Output(dto.value, "other")

    with pytest.raises(ValidationError, match="same JSON key 'other'"):
        run_app(HeavySwag(router))


def test_duplicate_request_aliases_are_rejected() -> None:
    class Input(NamedTuple):
        first: Annotated[str, Alias("key")]
        second: Annotated[str, Alias("key")]

    router = HeavyRouter("/")

    @router.post("/")
    async def echo(_: Request, dto: Input) -> str:
        return dto.first

    with pytest.raises(ValidationError, match="same JSON key 'key'"):
        run_app(HeavySwag(router))


def test_multiple_aliases_on_one_field_are_rejected() -> None:
    class Input(NamedTuple):
        value: Annotated[str, Alias("first"), Alias("second")]

    router = HeavyRouter("/")

    @router.post("/")
    async def echo(_: Request, dto: Input) -> str:
        return dto.value

    with pytest.raises(ValidationError, match="at most one Alias"):
        run_app(HeavySwag(router))


def test_query_cannot_have_a_json_alias() -> None:
    class Input(NamedTuple):
        value: Annotated[Query[str], Alias("key")]

    router = HeavyRouter("/")

    @router.post("/")
    async def echo(_: Request, dto: Input) -> str:
        return str(dto.value)

    with pytest.raises(ValidationError, match=r"Alias.*Query"):
        run_app(HeavySwag(router))


def test_routes_are_built_before_aliases_are_checked() -> None:
    class Invalid(NamedTuple):
        value: Annotated[str, Alias("")]

    router = HeavyRouter("/")
    child = HeavyRouter("/child")

    @router.post("/")
    async def echo(_: Request, dto: Invalid) -> str:
        return dto.value

    @child.get("/{missing}")
    async def get_child(_: Request, __: UserRequest) -> str:
        return "ok"

    router.include_router(child)
    with pytest.raises(RouteTreeError, match="no matching field"):
        run_app(HeavySwag(router))


def test_invalid_error_response_alias(tmp_path: Path) -> None:
    class ErrorBody(NamedTuple):
        message: Annotated[str, Alias("")]

    def schema(_: Exception, __: int, message: str) -> ErrorBody:
        return ErrorBody(message)

    app = HeavySwag(HeavyRouter("/"), err_handler=ErrorHandler(schema=schema))
    _assert_invalid_alias(app, r"ErrorBody.*message.*Alias", tmp_path)
