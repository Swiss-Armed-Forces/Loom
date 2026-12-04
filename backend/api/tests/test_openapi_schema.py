from api.api import init_api


def test_served_schema_keeps_the_null_branch_of_optional_fields():
    """Every consumer but the TypeScript generator reads the schema the API serves.

    The generator's workaround collapses `str | None` to `str`, which types an optional
    field as required -- the defect a generated client exists to prevent. It is applied
    by `generate-frontend-api` and must not reach the app.
    """
    schema = init_api(collect_metrics=False).openapi()

    # A file at the root of a source has no parent, so this one is genuinely
    # nullable and a client that types it `str` is wrong about real responses.
    parent_id = schema["components"]["schemas"]["GetFilePreviewResponse"]["properties"][
        "parent_id"
    ]

    assert {"type": "null"} in parent_id["anyOf"]
