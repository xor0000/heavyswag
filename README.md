# Heavy Swag API Framework 🏆🔥

A disruptor in the world of Python frameworks. Absolutely clean and fresh. [documentation](https://xor0000.github.io/heavyswag/) | [pypi](https://pypi.org/project/heavyswag/).


```shell
uv add heavyswag
```
___

# Example

```python
class CreateUserRequest(NamedTuple):
    name: Annotated[
        Body[str],
        Alias("fullName"),
        StrField(min_len=2, max_len=80, strip_whitespace=True),
        DocField(description="The user's display name.", example="Sashka Uvelir"),
    ]
    age: Annotated[
        Body[int],
        Alias("userAge"),
        NumField(min=0, max=130),
        DocField(description="The user's age in years.", example=31),
    ]


class CreateUserResponse(NamedTuple):
    user_id: Annotated[str, Alias("userId")]
    name: Annotated[str, Alias("fullName")]
    age: Annotated[int, Alias("userAge")]


router = HeavyRouter("/")


@router.post(
    "/users",
    doc=DocController(
        headers={
            "x-user-id": DocParam(
                description="ID of the user making the request.",
                example="admin-123",
            ),
        },
    ),
)
async def create_user(
    request: Request,
    body: CreateUserRequest,
) -> CreateUserResponse:
    """Create a user and include the caller ID in the generated response ID.

    Validates the request body and reads the caller ID from a header.
    """
    caller_id = request.get_header("x-user-id") or "anonymous"
    
    return CreateUserResponse(
        user_id=f"{caller_id}-{body.name.lower().replace(' ', '-')}",
        name=body.name,
        age=body.age,
    )


if __name__ == "__main__":
    app = HeavySwag(router)
    
    generate_docs_html(app, "docs.html")
    run_app(app)
```


## Contributors

<a href="https://github.com/xor0000/heavyswag/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=xor0000/heavyswag" />
</a>


## Star History

<a href="https://www.star-history.com/?repos=xor0000%2Fheavyswag&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=xor0000/heavyswag&type=date&theme=dark&legend=top-left" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=xor0000/heavyswag&type=date&legend=top-left" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=xor0000/heavyswag&type=date&legend=top-left" />
 </picture>
</a>
