"""Single published and enforced JSON contract for both MCP transports."""
from __future__ import annotations

import inspect
import math
from typing import get_type_hints

from jsonschema import Draft202012Validator, validators
from pydantic import TypeAdapter


class ToolInputError(ValueError):
    pass


_StrictValidator = validators.extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine("integer", lambda _, value: type(value) is int),
)


def _json_value(value, depth=0):
    if depth > 64:
        raise ToolInputError("输入嵌套过深。")
    if isinstance(value, str):
        try:
            value.encode("utf8")
        except UnicodeEncodeError as exc:
            raise ToolInputError("输入含有非法 Unicode 字符。") from exc
    elif isinstance(value, (list, dict)):
        for part in value:
            _json_value(part, depth + 1)
        if isinstance(value, dict):
            for part in value.values():
                _json_value(part, depth + 1)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ToolInputError("输入数值必须是有限值。")


class ToolContract:
    def __init__(self, functions, refinements):
        self.functions = {f.__name__: f for f in functions}
        self.schemas = {}
        self.validators = {}
        for name, fn in self.functions.items():
            extra = refinements.get(name, {})
            fields = extra.get("properties", {})
            hints = get_type_hints(fn)
            properties = {}
            required = []
            for key, arg in inspect.signature(fn).parameters.items():
                inferred = TypeAdapter(hints.get(key, str)).json_schema()
                explicit = fields.get(key, {})
                if "type" in explicit:
                    inferred.pop("anyOf", None)
                field = {**inferred, **explicit}
                if field.get("type") == "string":
                    field.setdefault("maxLength", 131072)
                elif field.get("type") == "array":
                    field.setdefault("maxItems", 256)
                if arg.default is inspect.Parameter.empty or key in extra.get("required", ()):
                    required.append(key)
                elif arg.default is not None:
                    field.setdefault("default", arg.default)
                properties[key] = field
            schema = {"type": "object", "additionalProperties": False, "properties": properties}
            if required:
                schema["required"] = required
            self.schemas[name] = schema
            self.validators[name] = _StrictValidator(schema)

    def list_tools(self):
        return [{"name": name, "description": (f.__doc__ or "").strip(),
                 "inputSchema": self.schemas[name]} for name, f in self.functions.items()]

    def call(self, name, arguments):
        if not isinstance(name, str) or name not in self.functions:
            raise ToolInputError("未知工具。")
        values = {} if arguments is None else arguments
        if not isinstance(values, dict):
            raise ToolInputError("工具参数必须是对象。")
        _json_value(values)
        error = next(self.validators[name].iter_errors(values), None)
        if error is not None:
            # Never echo the invalid value: parameters may contain secrets.
            field = next(iter(error.path), "")
            label = f"（{field}）" if field in self.schemas[name]["properties"] else ""
            raise ToolInputError(f"工具参数不符合约束{label}。")
        return self.functions[name](**values)
