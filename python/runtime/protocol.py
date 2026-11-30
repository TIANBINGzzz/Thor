"""Strict business request models for the internal Agent Runtime."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re
from typing import Any, Mapping


PROTOCOL = "agent-run/v1"
MAX_TEXT_LENGTH = 1_000_000
MAX_STEERING_TEXT_LENGTH = 16_384
MAX_TOKEN_LENGTH = 16_384
MAX_PAYLOAD_BYTES = 65_536
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,255}$")
DOMAIN_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
DOMAIN_NAME = re.compile(rf"{DOMAIN_LABEL}(?:\.{DOMAIN_LABEL})*")


class ProtocolError(ValueError):
    """Raised when an internal request has an invalid business shape."""


def _payload(value: Any) -> dict[str, Any]:
    """校验业务 payload 的保留字段、层级、类型和大小，返回 JSON 深拷贝，非法输入抛出 ProtocolError。"""
    data = _object(value, "payload")
    reserved = {"credentials", "platformbearer", "authorization", "token", "apikey", "secret",
                "tenantid", "userid", "workflowref", "skill", "skills", "agent", "agents",
                "model", "tools", "mcp", "mcpservers", "mcps", "cwd", "workspace", "permissions",
                "inputschema", "outputschema"}

    def check(item: Any, depth: int) -> None:
        """递归校验业务值的深度、保留字段和 JSON 类型，拒绝非法输入。"""
        if depth > 16:
            raise ProtocolError("payload nesting exceeds 16 levels")
        if isinstance(item, dict):
            for key, child in item.items():
                if not isinstance(key, str) or key.lower().replace("_", "").replace("-", "") in reserved:
                    raise ProtocolError("payload contains a reserved or invalid key")
                check(child, depth + 1)
        elif isinstance(item, list):
            for child in item:
                check(child, depth + 1)
        elif item is not None and not isinstance(item, (str, bool, int, float)):
            raise ProtocolError("payload must contain JSON values")
        elif isinstance(item, float) and not math.isfinite(item):
            raise ProtocolError("payload numbers must be finite")

    check(dict(data), 0)
    encoded = json.dumps(dict(data), ensure_ascii=False, allow_nan=False)
    try:
        size = len(encoded.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ProtocolError("payload must contain valid UTF-8 text") from error
    if size > MAX_PAYLOAD_BYTES:
        raise ProtocolError("payload exceeds 65536 bytes")
    return json.loads(encoded)


def _object(value: Any, name: str) -> Mapping[str, Any]:
    """要求输入为映射对象，类型不符时报告对应协议字段。"""
    if not isinstance(value, Mapping):
        raise ProtocolError(f"{name} must be an object")
    return value


def _keys(value: Mapping[str, Any], allowed: set[str], name: str) -> None:
    """拒绝协议对象中未明确允许的字段。"""
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ProtocolError(f"{name} contains unsupported field(s): {', '.join(unknown)}")


def _id(value: Any, name: str, *, required: bool = True) -> str | None:
    """校验不透明标识的字符范围，仅允许可选标识缺失。"""
    if value is None:
        if required:
            raise ProtocolError(f"{name} is required")
        return None
    if not isinstance(value, str) or not SAFE_ID.fullmatch(value):
        raise ProtocolError(f"{name} must contain only letters, digits, '_' or '-'")
    return value


def _domain_name(value: Any) -> str:
    """校验请求级文件路由域名，拒绝 URL、端口、空白和非法 DNS 标签。"""
    if not isinstance(value, str) or len(value) > 253 or not DOMAIN_NAME.fullmatch(value):
        raise ProtocolError("domainName is invalid")
    return value


@dataclass(frozen=True)
class AttachmentRef:
    file_id: str
    purpose: str = "input"

    @classmethod
    def from_dict(cls, value: Any) -> "AttachmentRef":
        """校验输入的文件标识和用途，返回附件引用对象，不执行文件获取或授权。"""
        data = _object(value, "input.attachmentRefs[]")
        _keys(data, {"fileId", "purpose"}, "input.attachmentRefs[]")
        purpose = data.get("purpose", "input")
        if purpose not in {"input", "reference"}:
            raise ProtocolError("input.attachmentRefs[].purpose must be input or reference")
        return cls(_id(data.get("fileId"), "input.attachmentRefs[].fileId") or "", purpose)

    def to_dict(self) -> dict[str, str]:
        """将当前附件引用转换为包含 fileId 和 purpose 的协议字典。"""
        return {"fileId": self.file_id, "purpose": self.purpose}


@dataclass(frozen=True)
class Input:
    text: str = ""
    attachment_refs: tuple[AttachmentRef, ...] = ()

    @classmethod
    def from_dict(cls, value: Any) -> "Input":
        """校验输入文本和附件引用列表，返回 Input 对象。"""
        data = _object(value, "input")
        _keys(data, {"text", "attachmentRefs"}, "input")
        text = data.get("text", "")
        if not isinstance(text, str) or "\x00" in text or len(text) > MAX_TEXT_LENGTH:
            raise ProtocolError("input.text is invalid or too long")
        refs = data.get("attachmentRefs", [])
        if not isinstance(refs, list) or len(refs) > 64:
            raise ProtocolError("input.attachmentRefs must be an array with at most 64 entries")
        return cls(text=text, attachment_refs=tuple(AttachmentRef.from_dict(item) for item in refs))

    def to_dict(self) -> dict[str, Any]:
        """将当前输入转换为含 text 和 attachmentRefs 的协议字典。"""
        return {"text": self.text, "attachmentRefs": [item.to_dict() for item in self.attachment_refs]}


@dataclass(frozen=True)
class SteeringRequest:
    """当前 Run 的文本补充要求；不携带附件、凭据或执行配置。"""

    message_id: str
    text: str

    @classmethod
    def from_dict(cls, value: Any) -> "SteeringRequest":
        """校验运行中引导请求，拒绝空文本、命令前缀和越权字段。"""
        data = _object(value, "steering")
        _keys(data, {"messageId", "input"}, "steering")
        message_id = _id(data.get("messageId"), "messageId") or ""
        input_data = _object(data.get("input"), "input")
        _keys(input_data, {"text"}, "input")
        text = input_data.get("text")
        if (
            not isinstance(text, str)
            or not text.strip()
            or "\x00" in text
            or len(text) > MAX_STEERING_TEXT_LENGTH
            or text.lstrip().startswith(("/", "!"))
        ):
            raise ProtocolError("steering.input.text is invalid")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ProtocolError("steering.input.text must be valid UTF-8") from error
        return cls(message_id=message_id, text=text)

    def to_dict(self) -> dict[str, Any]:
        """转换为内部请求形状；只返回业务文本和消息标识。"""
        return {"messageId": self.message_id, "input": {"text": self.text}}


@dataclass(frozen=True)
class Credentials:
    platform_bearer: str | None = field(default=None, repr=False)

    @classmethod
    def from_dict(cls, value: Any = None) -> "Credentials":
        """校验凭据字典的结构并返回 Credentials，未提供输入时返回空凭据；不验证 Token 的业务有效性。"""
        if value is None:
            return cls()
        data = _object(value, "credentials")
        _keys(data, {"platformBearer"}, "credentials")
        token = data.get("platformBearer")
        if token is not None and (
            not isinstance(token, str) or not token.strip() or len(token) > MAX_TOKEN_LENGTH or "\x00" in token
        ):
            raise ProtocolError("credentials.platformBearer is invalid")
        return cls(token)

    def to_dict(self, *, include_secret: bool = False) -> dict[str, str]:
        """将当前凭据转为字典，默认返回空字典，仅显式启用 include_secret 时包含业务 Token。"""
        return {"platformBearer": self.platform_bearer} if include_secret and self.platform_bearer else {}


@dataclass(frozen=True)
class AgentRunRequest:
    protocol: str
    run_id: str
    message_id: str
    capability_ref: str | None
    domain_name: str
    input: Input
    business_session_id: str | None = None
    credentials: Credentials = field(default_factory=Credentials)
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, value: Any) -> "AgentRunRequest":
        """校验请求字典的协议版本、标识和业务输入，返回 AgentRunRequest，非法字段抛出 ProtocolError。"""
        data = _object(value, "request")
        _keys(
            data,
            {"protocol", "runId", "messageId", "businessSessionId", "capabilityRef", "domainName", "input", "credentials", "payload"},
            "request",
        )
        if data.get("protocol") != PROTOCOL:
            raise ProtocolError(f"protocol must be {PROTOCOL}")
        request = cls(
            protocol=PROTOCOL,
            run_id=_id(data.get("runId"), "runId") or "",
            message_id=_id(data.get("messageId"), "messageId") or "",
            business_session_id=_id(data.get("businessSessionId"), "businessSessionId", required=False),
            capability_ref=_id(data.get("capabilityRef"), "capabilityRef", required=False),
            domain_name=_domain_name(data.get("domainName")),
            input=Input.from_dict(data.get("input")),
            credentials=Credentials.from_dict(data.get("credentials")),
            payload=_payload(data.get("payload", {})),
        )
        if not request.input.text.strip() and not request.input.attachment_refs and not request.payload:
            raise ProtocolError("request must include text, attachmentRefs or payload")
        return request

    def to_dict(self, *, include_credentials: bool = False) -> dict[str, Any]:
        """将当前 Run 请求序列化为协议字典，默认省略凭据，并移除值为 None 或空字典的字段。"""
        result: dict[str, Any] = {
            "protocol": self.protocol,
            "runId": self.run_id,
            "messageId": self.message_id,
            "businessSessionId": self.business_session_id,
            "capabilityRef": self.capability_ref,
            "domainName": self.domain_name,
            "input": self.input.to_dict(),
            "payload": self.payload,
        }
        if include_credentials:
            result["credentials"] = self.credentials.to_dict(include_secret=True)
        return {key: value for key, value in result.items() if value not in (None, {})}

__all__ = [
    "AgentRunRequest", "AttachmentRef", "Credentials", "Input", "SteeringRequest",
    "PROTOCOL", "ProtocolError",
]
