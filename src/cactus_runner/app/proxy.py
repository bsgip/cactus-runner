import http
from dataclasses import dataclass, field
from datetime import UTC, datetime

from aiohttp import client, web
from envoy.server.api.response import SEP_XML_MIME
from lxml import etree
from multidict import CIMultiDict

from cactus_runner import CSIP_AUS_VERSION_URI
from cactus_runner.app.env import ENVOY_PROXY_PREFIX, MOUNT_POINT
from cactus_runner.app.uri import uri_path_join
from cactus_runner.models import ActiveTestProcedure, ForcedResponseStatusOverride

SEP2_NAMESPACE = "urn:ieee:std:2030.5:ns"


@dataclass
class ProxyResult:
    """The result of proxying a request. What was sent and the raw response"""

    uri: str
    request_method: str
    request_body: bytes
    request_encoding: str | None
    request_headers: CIMultiDict[str]

    response: web.Response
    response_timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))


async def do_proxy(method: str, headers: CIMultiDict[str], remote_url: str, request_body: bytes) -> web.Response:
    async with client.request(
        method, remote_url, headers=headers, allow_redirects=False, data=request_body
    ) as response:
        return web.Response(
            headers=response.headers.copy(), status=http.HTTPStatus(response.status), body=await response.read()
        )


def find_active_forced_response_status_override(
    relative_url: str, overrides: list[ForcedResponseStatusOverride]
) -> ForcedResponseStatusOverride | None:
    """Finds the still active override matching relative_url, if any"""
    now = datetime.now(UTC)
    for override in overrides:
        if override.route != relative_url:
            continue
        if override.expires_at is not None and now >= override.expires_at:
            return None  # This override has lapsed - fall through to being served normally
        return override
    return None


def rewrite_sep_xml(body: bytes, namespace_prefixes: dict[str, str], link_hrefs: dict[str, str]) -> bytes:
    """Re-serialises body (semantically unchanged) with namespace_prefixes (keyed by "sep2" / "csipaus") declared on
    the root element and the href of every link element with a local name in link_hrefs replaced."""
    source = etree.fromstring(body)
    uris = {"sep2": SEP2_NAMESPACE, "csipaus": CSIP_AUS_VERSION_URI}
    new_prefixes = {uris[k]: prefix for k, prefix in namespace_prefixes.items()}
    nsmap = {p: u for p, u in source.nsmap.items() if u not in new_prefixes} | {p: u for u, p in new_prefixes.items()}

    def copy(element: etree._Element, parent: etree._Element | None) -> etree._Element:
        if parent is None:
            # lxml-stubs omit the None (default namespace) key that lxml itself accepts
            new = etree.Element(element.tag, element.attrib, nsmap=nsmap)  # ty: ignore[invalid-argument-type]
        else:
            new = etree.SubElement(parent, element.tag, element.attrib)
        new.text, new.tail = element.text, element.tail
        for child in element:
            copy(child, new)
        return new

    root = copy(source, None)
    for link, href in link_hrefs.items():
        for element in root.iter(f"{{*}}{link}"):
            element.set("href", href)
    return etree.tostring(root)


async def proxy_request(
    request: web.Request, remote_url: str, relative_url: str, active_test_procedure: ActiveTestProcedure
) -> ProxyResult:
    request_body = await request.read()
    request_headers = request.headers.copy()
    request_method = request.method

    forced_override = find_active_forced_response_status_override(
        relative_url, active_test_procedure.forced_response_status_overrides
    )

    # Forward the request to the reference server
    if forced_override is not None:
        # Intercept before ever reaching the reference server and return the forced status instead
        response_headers = CIMultiDict()
        if forced_override.retry_after_seconds is not None:
            response_headers["Retry-After"] = str(forced_override.retry_after_seconds)
        response = web.Response(status=http.HTTPStatus(forced_override.status), headers=response_headers)
    elif active_test_procedure.communications_disabled:
        # We simulate communication loss as a series of HTTP 500 responses
        response = web.Response(status=http.HTTPStatus.INTERNAL_SERVER_ERROR, body="COMMS DISABLED")
    else:
        response = await do_proxy(request_method, request_headers, remote_url, request_body)

        # Rewrite the utility server's XML (eg: different namespace prefixes) if the test procedure has asked for it
        if (
            (active_test_procedure.namespace_prefixes or active_test_procedure.link_href_overrides)
            and 200 <= response.status < 300
            and response.content_type == SEP_XML_MIME
            and isinstance(response.body, bytes)
            and response.body
        ):
            link_hrefs = {
                o.link: uri_path_join(MOUNT_POINT, ENVOY_PROXY_PREFIX, o.href)
                for o in active_test_procedure.link_href_overrides
            }
            body = rewrite_sep_xml(response.body, active_test_procedure.namespace_prefixes, link_hrefs)
            headers = response.headers.copy()
            headers.popall("Content-Length", None)  # It was copied from the original response so will be wrong now
            response = web.Response(headers=headers, status=response.status, body=body)

    return ProxyResult(
        uri=remote_url,
        request_method=request.method,
        request_body=request_body,
        request_encoding=request.charset,
        request_headers=request_headers,
        response=response,
        response_timestamp=datetime.now(UTC),
    )
