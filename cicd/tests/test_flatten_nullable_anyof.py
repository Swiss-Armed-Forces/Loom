"""Unit tests for the TypeScript generator's nullable-``anyOf`` workaround.

The rewrite is the only thing between the schema the API serves and the TypeScript
client, and it is lossy on purpose. What is worth pinning is where it stops: a branch it
does not understand has to raise rather than quietly hand the generator a schema it
reads as something else.
"""

import pytest

from flatten_nullable_anyof import flatten_nullable_anyof


def _schema(component: dict) -> dict:
    return {"components": {"schemas": {"Thing": component}}}


def test_a_null_branch_is_dropped_and_the_property_becomes_optional():
    schema = _schema(
        {
            "properties": {
                "parent_id": {"anyOf": [{"type": "string"}, {"type": "null"}]}
            },
            "required": ["parent_id"],
        }
    )

    result = flatten_nullable_anyof(schema)

    thing = result["components"]["schemas"]["Thing"]
    assert thing["properties"]["parent_id"] == {"type": "string"}
    assert thing["required"] == []


def test_an_anyof_that_is_not_a_nullable_type_is_rejected():
    """A union the rewrite cannot collapse is a client typed wrongly, not a warning."""
    schema = _schema(
        {
            "properties": {
                "value": {
                    "anyOf": [{"type": "string"}, {"type": "integer"}, {"type": "null"}]
                }
            }
        }
    )

    with pytest.raises(NotImplementedError):
        flatten_nullable_anyof(schema)


def test_a_parameter_keeps_the_description_the_null_branch_sat_beside():
    """The outer schema carries the metadata; collapsing onto the branch loses it."""
    schema = _schema({})
    schema["paths"] = {
        "/v1/files": {
            "get": {
                "parameters": [
                    {
                        "name": "after",
                        "schema": {
                            "anyOf": [{"type": "string"}, {"type": "null"}],
                            "description": "Where to resume from.",
                        },
                    }
                ]
            }
        }
    }

    result = flatten_nullable_anyof(schema)

    assert result["paths"]["/v1/files"]["get"]["parameters"][0]["schema"] == {
        "type": "string",
        "description": "Where to resume from.",
    }
