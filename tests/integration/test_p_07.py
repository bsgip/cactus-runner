import io
import zipfile
from http import HTTPStatus
from urllib.parse import quote

import pytest
from aiohttp import ClientSession, ClientTimeout
from cactus_schema.runner import RunnerStatus, RunRequest
from cactus_test_definitions import CSIPAusVersion
from cactus_test_definitions.client import TestProcedureId
from lxml import etree
from pytest_aiohttp.plugin import TestClient

from cactus_runner.client import RunnerClient
from tests.integration.certificate1 import TEST_CERTIFICATE_LFDI, TEST_CERTIFICATE_PEM, TEST_CERTIFICATE_SFDI

URI_ENCODED_CERT = quote(TEST_CERTIFICATE_PEM.decode())
HEADERS = {"ssl-client-cert": URI_ENCODED_CERT}
XML_HEADERS = {**HEADERS, "Content-Type": "application/sep+xml"}

CSIPAUS = "https://csipaus.org/ns"
EDEV_XML = (
    f'<EndDevice xmlns="urn:ieee:std:2030.5:ns"><lFDI>{TEST_CERTIFICATE_LFDI}</lFDI>'
    f"<sFDI>{TEST_CERTIFICATE_SFDI}</sFDI><changedTime>1759733047</changedTime></EndDevice>"
)
CONNECTION_POINT_XML = (
    '<ConnectionPoint xmlns="https://csipaus.org/ns"><connectionPointId>1234567890</connectionPointId>'
    "</ConnectionPoint>"
)


@pytest.mark.slow
@pytest.mark.anyio
@pytest.mark.parametrize("follow_link, expected_pass", [(True, True), (False, False)])
async def test_p_07(cactus_runner_client: TestClient, run_request_generator, follow_link: bool, expected_pass: bool):
    """P-07 serves re-prefixed XML. A client that reads the (moved) ConnectionPointLink passes, a client that uses
    the default ConnectionPoint href fails"""
    run_request: RunRequest = run_request_generator(
        TestProcedureId.P_07, None, TEST_CERTIFICATE_PEM.decode(), CSIPAusVersion.RELEASE_1_2, None
    )
    async with ClientSession(base_url=cactus_runner_client.make_url("/"), timeout=ClientTimeout(30)) as session:
        init_response = await RunnerClient.initialise(session, run_request)
        assert init_response.is_started

    # DeviceCapability is served with sep2 under "ns1" (no default namespace)
    result = await cactus_runner_client.get("/dcap", headers=HEADERS)
    assert result.status == HTTPStatus.OK, await result.text()
    dcap = etree.fromstring(await result.read())
    assert dcap.prefix == "ns1"
    assert None not in dcap.nsmap

    # In-band registration
    result = await cactus_runner_client.post("/edev", data=EDEV_XML, headers=XML_HEADERS)
    assert result.status == HTTPStatus.CREATED, await result.text()
    edev_href = result.headers["Location"]

    # The EndDevice has its ConnectionPointLink under "ns2" with a randomised href
    result = await cactus_runner_client.get(edev_href, headers=HEADERS)
    assert result.status == HTTPStatus.OK, await result.text()
    edev = etree.fromstring(await result.read())
    assert edev.prefix == "ns1"
    cp_link = edev.find(f"{{{CSIPAUS}}}ConnectionPointLink")
    assert cp_link is not None
    assert cp_link.prefix == "ns2"
    cp_href = cp_link.get("href")
    assert cp_href and cp_href != f"{edev_href}/cp"

    # PUT the ConnectionPoint - either via the link (correct) or the default envoy href (incorrect)
    put_href = cp_href if follow_link else f"{edev_href}/cp"
    await cactus_runner_client.put(put_href, data=CONNECTION_POINT_XML, headers=XML_HEADERS)

    # Either PUT will finish the test - pull the results
    result = await cactus_runner_client.post("/finalize")
    assert result.status == HTTPStatus.OK, await result.text()
    zip_file = zipfile.ZipFile(io.BytesIO(await result.read()))
    summary_file = next(n for n in zip_file.namelist() if n.startswith("CactusTestProcedureSummary"))
    summary = RunnerStatus.from_json(zip_file.read(summary_file).decode())

    # Using the default href means the PUT-CP step never completes and the ConnectionPoint is never stored
    assert {c.type: c.success for c in summary.criteria} == {
        "all-steps-complete": expected_pass,
        "end-device-contents": expected_pass,
    }, summary.criteria
