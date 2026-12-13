"""Extras for the API docs: a request body example per installed check, and example curl commands."""
import json
import re
import shlex

from fastapi import FastAPI

from transect.checks import REGISTRY

# a path parameter, such as {host_id}, which the commands send as a shell variable, $HOST_ID
PATH_PARAM = re.compile(r"\{(\w+)\}")


def first_example(schema: dict) -> dict:
    """Return a JSON schema's first example.

    Args:
        schema: A JSON schema, such as a pydantic model's.

    Returns:
        The first of its examples, or {} if it has none (missing or an empty list).
    """
    return (schema.get("examples") or [{}])[0]

def check_examples() -> dict:
    """Build one request body example per installed check for the API docs, from each Config's schema.

    A Config with no examples, or an empty list, gets an empty config rather than stopping the app loading.

    Returns:
        OpenAPI examples for PUT /api/hosts/{host_id}/checks/{check_name}, keyed by check name, in name order.
    """
    return {
        name: {"summary": name, "value": {
            "config": first_example(cls.Config.model_json_schema()),
        }}
        for name, cls in sorted(REGISTRY.items())
    }

def curl_command(method: str, path: str, body: dict | None = None, *, auth: bool = False) -> str:
    """Build the curl command for one request to $TRANSECT_URL.

    Path parameters become shell variables ({host_id} → $HOST_ID). Left in, curl would read them as a glob
    and request the literal name.

    Args:
        method: The HTTP method, in any case.
        path: The route's path, with any {parameters}.
        body: The JSON body to send, or None to send none.
        auth: Send $TRANSECT_API_KEY as a bearer token.

    Returns:
        The command, on one line.
    """
    url = "$TRANSECT_URL" + PATH_PARAM.sub(lambda match: f"${match[1].upper()}", path)
    command = f'curl -X {method.upper()} "{url}"'
    if auth:
        command += ' -H "Authorization: Bearer $TRANSECT_API_KEY"'
    if body is not None:
        command += f' -H "Content-Type: application/json" -d {shlex.quote(json.dumps(body))}'
    return command

def curl_commands(method: str, path: str, operation: dict, models: dict) -> list[str]:
    """Build example curl commands for an endpoint: one per named body example, otherwise just one.

    Args:
        method: The HTTP method.
        path: The route's path.
        operation: The endpoint's operation object from the OpenAPI schema.
        models: The schema's components/schemas, to find a body model's example.

    Returns:
        One command per named body example, or a single command.
    """
    auth = "security" in operation  # FastAPI lists the bearer scheme on routes that require a key
    content = operation.get("requestBody", {}).get("content", {}).get("application/json")
    if content is None:
        return [curl_command(method, path, auth=auth)]
    if "examples" in content:  # named after the check they configure, see check_examples
        return [curl_command(method, path.replace("{check_name}", name), example["value"], auth=auth)
                for name, example in content["examples"].items()]
    model = models.get(content["schema"].get("$ref", "").rsplit("/", 1)[-1], {})
    return [curl_command(method, path, first_example(model), auth=auth)]

def add_curl_examples(app: FastAPI) -> None:
    """Append example curl commands to every endpoint's description in the API docs.

    Args:
        app: The app whose OpenAPI schema to extend. Its openapi method is replaced.
    """
    generate = app.openapi

    def openapi() -> dict:
        """Generate the schema once, adding the commands, and reuse it after that.

        Returns:
            The app's OpenAPI schema, with the commands added.
        """
        if app.openapi_schema:
            return app.openapi_schema
        schema = generate()
        models = schema.get("components", {}).get("schemas", {})
        for path, operations in schema["paths"].items():
            for method, operation in operations.items():
                commands = "\n".join(curl_commands(method, path, operation, models))
                operation["description"] = f"{operation.get('description', '')}\n\n```bash\n{commands}\n```"
        return schema

    app.openapi = openapi
