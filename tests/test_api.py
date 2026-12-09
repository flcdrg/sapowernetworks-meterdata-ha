"""Tests for SA Power Networks API client."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any, Never, Self

import aiohttp
import pytest

from custom_components.sapowernetworks.api import (
    SalesforceMethod,
    SAPowerNetworksApiClient,
    SAPowerNetworksApiClientAuthenticationError,
    SAPowerNetworksApiClientCommunicationError,
    SAPowerNetworksApiClientParseError,
    SAPowerNetworksApiClientPasswordExpiredError,
    SAPowerNetworksApiClientSummaryRetrievalError,
    _is_summary_csv_payload,
    _merge_csv_chunks,
    _merge_nem12_chunks,
    _parse_ver,
    _split_date_range,
)
from custom_components.sapowernetworks.const import (
    ACCUMULATED_REPORT_MAX_RANGE,
    DETAILED_REPORT_MAX_RANGE,
)
from custom_components.sapowernetworks.parsing import parse_nem12_content


def test_extract_redirect_link() -> None:
    """Redirect helper should extract the Salesforce frontdoor URL."""
    body = (
        "window.location.handleRedirect('https://example.test/frontdoor.jsp?sid=123')"
    )
    assert (
        SAPowerNetworksApiClient._extract_redirect_link(body)
        == "https://example.test/frontdoor.jsp?sid=123"
    )


def test_extract_redirect_link_window_location_href() -> None:
    """Redirect helper should extract plain window.location.href redirects."""
    body = 'window.location.href = "/meterdata/secur/frontdoor.jsp?sid=abc"'
    assert (
        SAPowerNetworksApiClient._extract_redirect_link(body)
        == "/meterdata/secur/frontdoor.jsp?sid=abc"
    )


def test_extract_form_action_prefers_html_action() -> None:
    """Form action helper should resolve form action when available."""
    html = '<form id="login" action="/meterdata/CADSiteLogin?refURL=x"></form>'
    fallback = "https://customer.portal.sapowernetworks.com.au/meterdata/CADSiteLogin"
    assert (
        SAPowerNetworksApiClient._extract_form_action(html, fallback)
        == "https://customer.portal.sapowernetworks.com.au/meterdata/CADSiteLogin?refURL=x"
    )


def test_extract_form_action_fallback_when_missing() -> None:
    """Form action helper should fall back to current page URL."""
    fallback = "https://customer.portal.sapowernetworks.com.au/meterdata/CADSiteLogin"
    assert (
        SAPowerNetworksApiClient._extract_form_action("<html></html>", fallback)
        == fallback
    )


def test_extract_hidden_inputs_preserves_values() -> None:
    """Hidden input extraction should preserve values from live-style input tags."""
    html = (
        '<input type="hidden" '
        'name="loginPage:SiteTemplate:siteLogin:loginComponent:loginForm" '
        'value="loginPage:SiteTemplate:siteLogin:loginComponent:loginForm" />'
        '<input type="hidden" '
        'id="com.salesforce.visualforce.ViewState" '
        'name="com.salesforce.visualforce.ViewState" '
        'value="viewstate-value" />'
        '<input type="hidden" '
        'id="com.salesforce.visualforce.ViewStateVersion" '
        'name="com.salesforce.visualforce.ViewStateVersion" '
        'value="1" />'
        '<input type="hidden" '
        'id="com.salesforce.visualforce.ViewStateMAC" '
        'name="com.salesforce.visualforce.ViewStateMAC" '
        'value="mac-value" />'
    )

    hidden = SAPowerNetworksApiClient._extract_hidden_inputs(html)

    assert (
        hidden["loginPage:SiteTemplate:siteLogin:loginComponent:loginForm"]
        == "loginPage:SiteTemplate:siteLogin:loginComponent:loginForm"
    )
    assert hidden["com.salesforce.visualforce.ViewState"] == "viewstate-value"
    assert hidden["com.salesforce.visualforce.ViewStateVersion"] == "1"
    assert hidden["com.salesforce.visualforce.ViewStateMAC"] == "mac-value"


def test_extract_vf_json() -> None:
    """VF helper should extract embedded remoting context JSON."""
    content = (
        "<html><script>Manager.add(new RemotingProviderImpl("
        '{"vf":{"vid":"066XYZ"},"actions":{},"service":"meterdata/apexremote"}'
        "));</script></html>"
    )
    extracted = SAPowerNetworksApiClient._extract_vf_json(content)
    assert (
        extracted
        == '{"vf":{"vid":"066XYZ"},"actions":{},"service":"meterdata/apexremote"}'
    )


def test_extract_vf_json_with_whitespace_before_closure() -> None:
    """VF helper should tolerate whitespace/newlines around the remoting call."""
    content = (
        "<html><script>Manager.add(new RemotingProviderImpl(\n"
        '{"vf":{"vid":"066XYZ"},"actions":{},"service":"meterdata/apexremote"}\n'
        "));</script></html>"
    )
    extracted = SAPowerNetworksApiClient._extract_vf_json(content)
    assert (
        extracted
        == '{"vf":{"vid":"066XYZ"},"actions":{},"service":"meterdata/apexremote"}'
    )


def test_resolve_method_uses_last_action_match() -> None:
    """Method resolver should use the last action containing the method name."""
    data_keys = json.dumps(
        {
            "vf": {"vid": "066AB"},
            "service": "meterdata/apexremote",
            "actions": {
                "FirstController": {
                    "ms": [
                        {
                            "name": "getNmiAssignments",
                            "ns": "",
                            "ver": 35,
                            "csrf": "C1",
                            "authorization": "A1",
                        }
                    ]
                },
                "SecondController": {
                    "ms": [
                        {
                            "name": "getNmiAssignments",
                            "ns": "",
                            "ver": 35,
                            "csrf": "C2",
                            "authorization": "A2",
                        }
                    ]
                },
            },
        }
    )

    method = SAPowerNetworksApiClient._resolve_method_from_json(
        data_keys,
        "getNmiAssignments",
    )
    assert method.action == "SecondController"
    assert method.csrf == "C2"
    assert method.authorization == "A2"


def test_resolve_method_missing_raises() -> None:
    """Resolver should raise auth error for unknown method name."""
    data_keys = '{"vf":{"vid":"x"},"service":"meterdata/apexremote","actions":{}}'
    with pytest.raises(SAPowerNetworksApiClientAuthenticationError):
        SAPowerNetworksApiClient._resolve_method_from_json(
            data_keys,
            "doesNotExist",
        )


def test_parse_ver_whole_decimal_to_int() -> None:
    """Whole decimal ver values should be emitted as int."""
    assert _parse_ver("35.0") == 35


def test_parse_ver_non_whole_decimal_stays_float() -> None:
    """Non-whole decimal ver values should be emitted as float."""
    assert _parse_ver("35.5") == 35.5


def test_split_date_range_uses_contiguous_90_day_blocks() -> None:
    """Long detailed requests should split into contiguous 90-day blocks."""
    start = datetime(2024, 1, 1, tzinfo=UTC)
    end = datetime(2024, 8, 1, tzinfo=UTC)

    blocks = _split_date_range(start, end, DETAILED_REPORT_MAX_RANGE)

    assert len(blocks) == 3
    assert blocks[0] == (start, start + timedelta(days=90))
    assert blocks[1] == (
        start + timedelta(days=90),
        start + timedelta(days=180),
    )
    assert blocks[2] == (start + timedelta(days=180), end)


def test_merge_nem12_chunks_deduplicates_wrapper_records() -> None:
    """Chunked NEM12 responses should merge with one header/footer and unique rows."""
    chunk_one = (
        "100,NEM12,202506081149,SAPN,NEMMCO\n"
        "200,20012345678,E1B1,E1,E1,,METER1,KWH,30,\n"
        "300,20260620,1.0,1.5,A\n"
        "900"
    )
    chunk_two = (
        "100,NEM12,202506081149,SAPN,NEMMCO\n"
        "200,20012345678,E1B1,E1,E1,,METER1,KWH,30,\n"
        "300,20260621,2.0,2.5,A\n"
        "900"
    )

    merged = _merge_nem12_chunks([chunk_one, chunk_two])

    assert merged.count("100,NEM12,202506081149,SAPN,NEMMCO") == 1
    assert merged.count("200,20012345678,E1B1,E1,E1,,METER1,KWH,30,") == 1
    assert "300,20260620,1.0,1.5,A" in merged
    assert "300,20260621,2.0,2.5,A" in merged
    assert merged.endswith("900")


def test_merge_nem12_chunks_preserves_channel_context() -> None:
    """Chunk merging should retain each channel and only deduplicate its own rows."""
    nmi = "20012345678"

    def _channel(suffix: str) -> str:
        return f"200,{nmi},E1B1,{suffix},{suffix},,METER1,KWH,30,"

    def _row(day: str, value: str) -> str:
        values = ",".join([value] * 48)
        return f"300,{day},{values},A"

    chunk_one = "\n".join(
        [
            "100,NEM12,202506081149,SAPN,NEMMCO",
            _channel("E1"),
            _row("20260620", "1.0"),
            _channel("B1"),
            _row("20260620", "1.0"),
            "900",
        ]
    )
    chunk_two = "\n".join(
        [
            "100,NEM12,202506081149,SAPN,NEMMCO",
            _channel("E1"),
            _row("20260620", "1.0"),
            _row("20260621", "1.5"),
            _channel("B1"),
            _row("20260620", "1.0"),
            _row("20260621", "2.5"),
            "900",
        ]
    )

    parsed = parse_nem12_content(_merge_nem12_chunks([chunk_one, chunk_two]))

    import_readings = parsed[(nmi, "E1")]
    export_readings = parsed[(nmi, "B1")]
    assert len(import_readings) == 96
    assert len(export_readings) == 96
    assert sum(reading.value_kwh or 0 for reading in import_readings) == 120.0
    assert sum(reading.value_kwh or 0 for reading in export_readings) == 168.0


def test_merge_csv_chunks_deduplicates_summary_rows() -> None:
    """Summary CSV chunks should merge unique rows while preserving order."""
    chunk_one = (
        "20012345678,1180281,kWh,A,12/09/2024,12/12/2024,837.000,0.000,1006.000,NN\n"
        "20012345678,1180281,kWh,A,12/12/2024,18/03/2025,1020.000,12.500,1165.000,NN"
    )
    chunk_two = (
        "20012345678,1180281,kWh,A,12/12/2024,18/03/2025,1020.000,12.500,1165.000,NN\n"
        "20012345678,1180281,kWh,A,18/03/2025,08/08/2025,999.000,10.000,1100.000,NN"
    )

    merged = _merge_csv_chunks([chunk_one, chunk_two])

    assert (
        merged.count(
            "20012345678,1180281,kWh,A,12/12/2024,18/03/2025,1020.000,12.500,1165.000,NN"
        )
        == 1
    )
    assert (
        "20012345678,1180281,kWh,A,18/03/2025,08/08/2025,999.000,10.000,1100.000,NN"
        in merged
    )


def test_is_summary_csv_payload_rejects_nem12_content() -> None:
    """Detailed NEM12 payloads must not be accepted as accumulated summary CSV."""
    payload = "200,20012345678,E1B1,E1,E1,,METER1,KWH,05,\n300,20260620,1.0,1.5,A\n900"
    assert _is_summary_csv_payload(payload) is False


def test_is_summary_csv_payload_accepts_summary_content() -> None:
    """Accumulated summary payloads should be accepted when rows parse cleanly."""
    payload = (
        "20012345678,1180281,kWh,A,12/09/2024,12/12/2024,837.000,0.000,1006.000,NN\n"
        "20012345678,1180281,kWh,A,12/12/2024,18/03/2025,1020.000,12.500,1165.000,NN"
    )
    assert _is_summary_csv_payload(payload) is True


@pytest.mark.asyncio
async def test_download_detailed_csv_falls_back_to_chunked_requests(
    monkeypatch,
) -> None:
    """Large detailed requests should fall back to 90-day chunk downloads."""
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=None,  # type: ignore[arg-type]
    )
    start = datetime(2024, 1, 1, tzinfo=UTC)
    end = datetime(2024, 8, 1, tzinfo=UTC)
    calls: list[tuple[datetime, datetime, int]] = []
    chunk_payloads = [
        (
            "100,NEM12,202506081149,SAPN,NEMMCO\n"
            "200,20012345678,E1B1,E1,E1,,METER1,KWH,30,\n"
            "300,20260620,1.0,1.5,A\n"
            "900"
        ),
        (
            "100,NEM12,202506081149,SAPN,NEMMCO\n"
            "200,20012345678,E1B1,E1,E1,,METER1,KWH,30,\n"
            "300,20260621,2.0,2.5,A\n"
            "900"
        ),
        (
            "100,NEM12,202506081149,SAPN,NEMMCO\n"
            "200,20012345678,E1B1,E1,E1,,METER1,KWH,30,\n"
            "300,20260622,3.0,3.5,A\n"
            "900"
        ),
    ]

    async def _fake_download_single(
        _nmi: str,
        block_start: datetime,
        block_end: datetime,
        job_id: int,
    ) -> str:
        calls.append((block_start, block_end, job_id))
        if len(calls) == 1:
            msg = "request too large"
            raise SAPowerNetworksApiClientCommunicationError(msg)
        return chunk_payloads[len(calls) - 2]

    monkeypatch.setattr(client, "_download_detailed_csv_single", _fake_download_single)

    merged = await client.download_detailed_csv("20012345678", start, end)

    assert len(calls) == 4
    assert calls[0] == (start, end, 0)
    assert calls[1][0] == start
    assert calls[1][1] == start + timedelta(days=90)
    assert calls[2][0] == start + timedelta(days=90)
    assert calls[3][1] == end
    assert merged.count("300,") == 3
    assert merged.count("200,20012345678,E1B1,E1,E1,,METER1,KWH,30,") == 1


@pytest.mark.asyncio
async def test_download_accumulated_summary_falls_back_when_rpc_returns_nem12(
    monkeypatch,
) -> None:
    """Accumulated summary fetch should fall back when RPC returns detailed NEM12."""
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=None,  # type: ignore[arg-type]
    )
    rpc_payload = (
        "200,20012345678,E1B1,E1,E1,,METER1,KWH,05,\n300,20260620,1.0,1.5,A\n900"
    )
    form_payload = (
        "20012345678,1180281,kWh,A,12/09/2024,12/12/2024,837.000,0.000,1006.000,NN"
    )

    async def _fake_data_from_method(
        **_kwargs: Any,
    ) -> list[dict[str, dict[str, str]]]:
        return [{"result": {"results": rpc_payload}}]

    async def _fake_form(*_args: Any, **_kwargs: Any) -> str:
        return form_payload

    monkeypatch.setattr(client, "_data_from_method", _fake_data_from_method)
    monkeypatch.setattr(
        client,
        "_download_accumulated_summary_csv_form",
        _fake_form,
    )

    result = await client.download_accumulated_summary_csv(
        "20012345678",
        datetime(2024, 1, 1, tzinfo=UTC),
        datetime(2024, 2, 1, tzinfo=UTC),
    )

    assert result == form_payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "end",
    [datetime(2024, 2, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)],
)
async def test_download_accumulated_summary_propagates_password_expiry(
    monkeypatch, end: datetime
) -> None:
    """Password expiry must bypass both full-range and chunked form fallbacks."""
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=None,  # type: ignore[arg-type]
    )
    error = SAPowerNetworksApiClientPasswordExpiredError("Password expired")

    async def _expired_rpc(**_kwargs: Any) -> Never:
        raise error

    async def _fail_form(*_args: Any, **_kwargs: Any) -> Never:
        msg = "Password expiry must not invoke form fallback"
        raise AssertionError(msg)

    monkeypatch.setattr(client, "_data_from_method", _expired_rpc)
    monkeypatch.setattr(client, "_download_accumulated_summary_csv_form", _fail_form)
    monkeypatch.setattr(
        client, "_download_accumulated_summary_csv_form_chunked", _fail_form
    )

    with pytest.raises(SAPowerNetworksApiClientPasswordExpiredError) as exc_info:
        await client.download_accumulated_summary_csv(
            "20012345678", datetime(2024, 1, 1, tzinfo=UTC), end
        )

    assert exc_info.value is error


@pytest.mark.asyncio
async def test_download_accumulated_summary_uses_rpc_when_summary_is_valid(
    monkeypatch,
) -> None:
    """Accumulated summary fetch should keep a valid RPC summary response."""
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=None,  # type: ignore[arg-type]
    )
    rpc_payload = (
        "20012345678,1180281,kWh,A,12/09/2024,12/12/2024,837.000,0.000,1006.000,NN"
    )

    async def _fake_data_from_method(
        **_kwargs: Any,
    ) -> list[dict[str, dict[str, str]]]:
        return [{"result": {"results": rpc_payload}}]

    async def _fail_form(*_args: Any, **_kwargs: Any) -> Never:
        msg = "form fallback should not be used"
        raise AssertionError(msg)

    monkeypatch.setattr(client, "_data_from_method", _fake_data_from_method)
    monkeypatch.setattr(
        client,
        "_download_accumulated_summary_csv_form",
        _fail_form,
    )

    result = await client.download_accumulated_summary_csv(
        "20012345678",
        datetime(2024, 1, 1, tzinfo=UTC),
        datetime(2024, 2, 1, tzinfo=UTC),
    )

    assert result == rpc_payload


@pytest.mark.asyncio
async def test_download_accumulated_summary_chunks_form_fallback(
    monkeypatch,
    caplog,
) -> None:
    """A rejected full-range request should fall back to bounded windows."""
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=None,  # type: ignore[arg-type]
    )
    start = datetime(2024, 1, 1, tzinfo=UTC)
    end = datetime(2027, 1, 1, tzinfo=UTC)
    calls: list[tuple[datetime, datetime]] = []
    chunks = [
        "20012345678,1180281,kWh,A,01/01/2024,31/12/2024,100.000,0.000,100.000,NN",
        "20012345678,1180281,kWh,A,01/01/2025,31/12/2025,200.000,0.000,300.000,NN",
        "20012345678,1180281,kWh,A,01/01/2026,01/01/2027,300.000,0.000,600.000,NN",
    ]

    async def _fake_data_from_method(
        **_kwargs: Any,
    ) -> list[dict[str, dict[str, str]]]:
        return [{"result": {"results": "200,not-summary"}}]

    async def _fake_form(
        _nmi: str,
        block_start: datetime,
        block_end: datetime,
    ) -> str:
        calls.append((block_start, block_end))
        if len(calls) == 1:
            msg = "retrieval failed"
            raise SAPowerNetworksApiClientSummaryRetrievalError(msg)
        return chunks[len(calls) - 2]

    monkeypatch.setattr(client, "_data_from_method", _fake_data_from_method)
    monkeypatch.setattr(
        client,
        "_download_accumulated_summary_csv_form",
        _fake_form,
    )

    with caplog.at_level("INFO"):
        result = await client.download_accumulated_summary_csv(
            "20012345678",
            start,
            end,
        )

    assert len(calls) == 3
    assert calls[0] == (start, end)
    assert calls[1] == (start, start + ACCUMULATED_REPORT_MAX_RANGE)
    assert calls[2] == (start + ACCUMULATED_REPORT_MAX_RANGE, end)
    assert result.count("20012345678") == 2
    assert "retrying with bounded windows" in caplog.text


@pytest.mark.asyncio
async def test_download_accumulated_summary_full_history_avoids_empty_old_windows(
    monkeypatch,
) -> None:
    """A valid full-history report must not be blocked by an empty early window."""
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=None,  # type: ignore[arg-type]
    )
    start = datetime(2000, 1, 1, tzinfo=UTC)
    end = datetime(2026, 11, 1, tzinfo=UTC)
    payload = "20012345678,1180281,kWh,A,18/03/2026,19/06/2026,100,0,100,NN"
    calls: list[tuple[datetime, datetime]] = []

    async def _fake_rpc(**_kwargs: Any) -> list[dict[str, dict[str, str]]]:
        return [{"result": {"results": "200,not-summary"}}]

    async def _fake_form(_nmi: str, block_start: datetime, block_end: datetime) -> str:
        calls.append((block_start, block_end))
        if (block_start, block_end) != (start, end):
            msg = (
                "Unexpected accumulated summary response "
                "(historical window has no data)"
            )
            raise SAPowerNetworksApiClientParseError(msg)
        return payload

    monkeypatch.setattr(client, "_data_from_method", _fake_rpc)
    monkeypatch.setattr(client, "_download_accumulated_summary_csv_form", _fake_form)

    result = await client.download_accumulated_summary_csv("20012345678", start, end)

    assert result == payload
    assert calls == [(start, end)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_type",
    [
        SAPowerNetworksApiClientAuthenticationError,
        SAPowerNetworksApiClientCommunicationError,
        SAPowerNetworksApiClientParseError,
    ],
)
async def test_download_accumulated_summary_full_history_preserves_errors(
    monkeypatch, error_type: type[Exception]
) -> None:
    """Unexpected full-history responses must not be hidden by chunk retries."""
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=None,  # type: ignore[arg-type]
    )
    start = datetime(2000, 1, 1, tzinfo=UTC)
    end = datetime(2026, 11, 1, tzinfo=UTC)
    calls: list[tuple[datetime, datetime]] = []

    async def _fake_rpc(**_kwargs: Any) -> list[dict[str, dict[str, str]]]:
        return [{"result": {"results": "200,not-summary"}}]

    async def _fake_form(
        _nmi: str, block_start: datetime, block_end: datetime
    ) -> Never:
        calls.append((block_start, block_end))
        msg = "full history request failed"
        raise error_type(msg)

    monkeypatch.setattr(client, "_data_from_method", _fake_rpc)
    monkeypatch.setattr(client, "_download_accumulated_summary_csv_form", _fake_form)

    with pytest.raises(error_type, match="full history request failed"):
        await client.download_accumulated_summary_csv("20012345678", start, end)

    assert calls == [(start, end)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failed_request", "status", "expected_error"),
    [
        ("get", 503, SAPowerNetworksApiClientCommunicationError),
        ("get", 403, SAPowerNetworksApiClientAuthenticationError),
        ("post", 503, SAPowerNetworksApiClientCommunicationError),
    ],
)
async def test_accumulated_summary_form_http_errors_are_reported(
    monkeypatch,
    failed_request: str,
    status: int,
    expected_error: type[Exception],
) -> None:
    """Summary form HTTP errors should not be mistaken for empty data."""
    html = (
        '<input type="hidden" '
        'name="com.salesforce.visualforce.ViewState" value="view-state">'
        '<input type="hidden" '
        'name="com.salesforce.visualforce.ViewStateMAC" value="mac">'
    )

    class _FakeResponse:
        def __init__(self, response_status: int, body: str) -> None:
            self.status = response_status
            self._body = body

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def text(self) -> str:
            return self._body

    class _FakeSession:
        def __init__(self) -> None:
            self.get_response = _FakeResponse(
                status if failed_request == "get" else 200,
                "" if failed_request == "get" else html,
            )
            self.post_response = _FakeResponse(
                status if failed_request == "post" else 200,
                "",
            )

        def get(self, *_args: Any, **_kwargs: Any) -> _FakeResponse:
            return self.get_response

        def post(self, *_args: Any, **_kwargs: Any) -> _FakeResponse:
            return self.post_response

        def request(
            self,
            method: str,
            *_args: Any,
            **_kwargs: Any,
        ) -> _FakeResponse:
            return self.get_response if method == "GET" else self.post_response

    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=_FakeSession(),  # type: ignore[arg-type]
    )

    async def _no_auth_needed() -> None:
        return None

    monkeypatch.setattr(client, "_ensure_authenticated", _no_auth_needed)

    with pytest.raises(expected_error, match=str(status)):
        await client._download_accumulated_summary_csv_form(
            "20012345678",
            datetime(2024, 1, 1, tzinfo=UTC),
            datetime(2024, 2, 1, tzinfo=UTC),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("portal_message", "expected_error"),
    [
        ("No data available", SAPowerNetworksApiClientParseError),
        (
            "An error occurred retrieving your data.",
            SAPowerNetworksApiClientSummaryRetrievalError,
        ),
    ],
)
async def test_accumulated_summary_form_reports_safe_response_metadata(
    monkeypatch,
    caplog,
    portal_message,
    expected_error,
) -> None:
    """Unexpected form responses should expose HTTP metadata, not response content."""
    html = (
        '<input type="hidden" '
        'name="com.salesforce.visualforce.ViewState" value="view-state">'
        '<input type="hidden" '
        'name="com.salesforce.visualforce.ViewStateMAC" value="mac">'
    )

    class _FakeResponse:
        def __init__(
            self,
            body: str,
            content_type: str = "text/html; charset=utf-8",
        ) -> None:
            self.status = 200
            self.headers = {"Content-Type": content_type}
            self._body = body

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def text(self) -> str:
            return self._body

    class _FakeSession:
        def request(
            self,
            method: str,
            *_args: Any,
            **_kwargs: Any,
        ) -> _FakeResponse:
            if method == "GET":
                return _FakeResponse(html)
            return _FakeResponse(
                '<html><input value="form-secret">'
                '<script>{"csrf":"script-secret"}</script>'
                f"<p>{portal_message} for user@example.com</p></html>"
            )

    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=_FakeSession(),  # type: ignore[arg-type]
    )

    async def _no_auth_needed() -> None:
        return None

    monkeypatch.setattr(client, "_ensure_authenticated", _no_auth_needed)

    with pytest.raises(
        expected_error,
        match=(
            r"HTTP 200, content type text/html, "
            r"requested 01/01/2024 through 01/02/2024"
        ),
    ) as exc_info:
        await client._download_accumulated_summary_csv_form(
            "20012345678",
            datetime(2024, 1, 1, tzinfo=UTC),
            datetime(2024, 2, 1, tzinfo=UTC),
        )

    assert "redacted response HTML:" not in caplog.text
    assert portal_message not in caplog.text
    assert "form-secret" not in caplog.text
    assert "script-secret" not in caplog.text
    assert "user@example.com" not in caplog.text
    assert portal_message not in str(exc_info.value)
    assert "<html>" not in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_fails", [False, True])
async def test_accumulated_summary_retries_retrieval_error_with_overlap(
    monkeypatch, *, retry_fails: bool
) -> None:
    """An empty incremental window needs valid overlapping CSV, not silent success."""
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=None,  # type: ignore[arg-type]
    )
    start = datetime(2026, 6, 20, tzinfo=UTC)
    end = datetime(2026, 11, 1, tzinfo=UTC)
    calls: list[tuple[datetime, datetime]] = []
    payload = "20012345678,1180281,kWh,A,18/03/2026,19/06/2026,100,0,100,NN"

    async def _fake_form(_nmi: str, block_start: datetime, block_end: datetime) -> str:
        calls.append((block_start, block_end))
        if len(calls) == 1 or retry_fails:
            msg = "retrieval failed"
            raise SAPowerNetworksApiClientSummaryRetrievalError(msg)
        return payload

    monkeypatch.setattr(client, "_download_accumulated_summary_csv_form", _fake_form)

    if retry_fails:
        with pytest.raises(SAPowerNetworksApiClientSummaryRetrievalError):
            await client._download_accumulated_summary_csv_form_chunked(
                "20012345678", start, end
            )
    else:
        result = await client._download_accumulated_summary_csv_form_chunked(
            "20012345678", start, end
        )
        assert result == payload

    assert calls == [
        (start, end),
        (end - ACCUMULATED_REPORT_MAX_RANGE, end),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_payload", ["", "<html>Unexpected response</html>"])
async def test_accumulated_summary_overlap_requires_valid_csv(
    monkeypatch, retry_payload: str
) -> None:
    """An empty or unexpected retry must not turn a failed sync into success."""
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=None,  # type: ignore[arg-type]
    )
    calls = 0

    async def _fake_form(*_args: Any) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            msg = "retrieval failed"
            raise SAPowerNetworksApiClientSummaryRetrievalError(msg)
        return retry_payload

    monkeypatch.setattr(client, "_download_accumulated_summary_csv_form", _fake_form)
    with pytest.raises(
        SAPowerNetworksApiClientParseError, match="retry returned no valid CSV"
    ):
        await client._download_accumulated_summary_csv_form_chunked(
            "20012345678",
            datetime(2026, 6, 20, tzinfo=UTC),
            datetime(2026, 11, 1, tzinfo=UTC),
        )
    assert calls == 2


@pytest.mark.asyncio
async def test_accumulated_summary_full_window_does_not_retry_retrieval_error(
    monkeypatch,
) -> None:
    """A failing full history window cannot be broadened beyond the portal limit."""
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=None,  # type: ignore[arg-type]
    )
    calls = 0

    async def _fake_form(*_args: Any) -> str:
        nonlocal calls
        calls += 1
        msg = "retrieval failed"
        raise SAPowerNetworksApiClientSummaryRetrievalError(msg)

    monkeypatch.setattr(client, "_download_accumulated_summary_csv_form", _fake_form)
    end = datetime(2026, 11, 1, tzinfo=UTC)
    with pytest.raises(SAPowerNetworksApiClientSummaryRetrievalError):
        await client._download_accumulated_summary_csv_form_chunked(
            "20012345678", end - ACCUMULATED_REPORT_MAX_RANGE, end
        )
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["rpc", "form_get", "form_post"])
async def test_portal_responses_detect_password_expiry(
    monkeypatch, operation: str
) -> None:
    """Expiry responses must stop parsing and retries, even with a cached login."""
    expired_page = "<html><head><title>Change Password</title></head></html>"
    form_page = (
        '<input type="hidden" '
        'name="com.salesforce.visualforce.ViewState" value="view-state">'
        '<input type="hidden" '
        'name="com.salesforce.visualforce.ViewStateMAC" value="mac">'
    )
    expected_methods = ["POST"] if operation == "rpc" else ["GET"]
    if operation == "form_post":
        expected_methods.append("POST")

    class _FakeResponse:
        status = 200

        def __init__(self, body: str) -> None:
            self._body = body
            self.headers = {"Content-Type": "text/html"}

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def text(self) -> str:
            return self._body

    class _FakeSession:
        def __init__(self) -> None:
            self.methods: list[str] = []

        def request(self, method: str, *_args: Any, **_kwargs: Any) -> _FakeResponse:
            self.methods.append(method)
            assert self.methods == expected_methods[: len(self.methods)]
            body = (
                form_page
                if operation == "form_post" and method == "GET"
                else expired_page
            )
            return _FakeResponse(body)

    session = _FakeSession()
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=session,  # type: ignore[arg-type]
    )
    client._is_authenticated = True

    async def _resolve_method(**_kwargs: Any) -> SalesforceMethod:
        return SalesforceMethod(
            action="Controller",
            service="meterdata/apexremote",
            vid="vid",
            csrf="csrf",
            ns="",
            ver="35",
            authorization="auth",
        )

    monkeypatch.setattr(client, "resolve_method", _resolve_method)

    if operation == "rpc":
        request = client._data_from_method("apex/dashboard", "downloadNMIData", None)
    else:
        request = client._download_accumulated_summary_csv_form_chunked(
            "20012345678",
            datetime(2024, 1, 1, tzinfo=UTC),
            datetime(2024, 2, 1, tzinfo=UTC),
        )
    with pytest.raises(SAPowerNetworksApiClientPasswordExpiredError):
        await request

    assert session.methods == expected_methods
    assert client._is_authenticated is False


@pytest.mark.asyncio
async def test_accumulated_summary_form_rejects_unexpected_nonempty_payload(
    monkeypatch,
) -> None:
    """Unexpected form responses should not be silently discarded as no data."""
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=None,  # type: ignore[arg-type]
    )

    async def _fake_form(*_args: Any, **_kwargs: Any) -> str:
        return "<html>Unexpected portal response</html>"

    monkeypatch.setattr(
        client,
        "_download_accumulated_summary_csv_form",
        _fake_form,
    )

    with pytest.raises(
        SAPowerNetworksApiClientParseError,
        match="Unexpected accumulated summary response",
    ):
        await client._download_accumulated_summary_csv_form_chunked(
            "20012345678",
            datetime(2024, 1, 1, tzinfo=UTC),
            datetime(2024, 2, 1, tzinfo=UTC),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["rpc", "login", "summary", "probe"])
@pytest.mark.parametrize(
    "network_error_type",
    [TimeoutError, aiohttp.ClientConnectionError],
)
async def test_portal_network_errors_are_normalized(
    monkeypatch,
    operation: str,
    network_error_type: type[Exception],
) -> None:
    """Network errors should be normalized or handled by the session probe."""
    fake_secret = "synthetic-test-value"

    class _FailingRequest:
        async def __aenter__(self) -> Never:
            msg = "simulated request timeout"
            raise network_error_type(msg)

        async def __aexit__(self, *_args: object) -> None:
            return None

    class _FailingSession:
        def request(self, *_args: Any, **_kwargs: Any) -> _FailingRequest:
            return _FailingRequest()

        def post(self, *_args: Any, **_kwargs: Any) -> _FailingRequest:
            return _FailingRequest()

    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=_FailingSession(),  # type: ignore[arg-type]
    )
    method = SalesforceMethod(
        action="Controller",
        service="meterdata/apexremote",
        vid="vid",
        csrf="csrf",
        ns="",
        ver="1",
        authorization="authorization",
    )

    async def _no_auth_needed() -> None:
        return None

    async def _make_request() -> None:
        if operation == "rpc":
            await client.invoke_rpc(
                "CADRequestMeterData",
                "downloadNMIData",
                method,
                None,
            )
        elif operation == "login":
            await client._perform_login()
        else:
            monkeypatch.setattr(client, "_ensure_authenticated", _no_auth_needed)
            await client._download_accumulated_summary_csv_form(
                "20012345678",
                datetime(2024, 1, 1, tzinfo=UTC),
                datetime(2024, 2, 1, tzinfo=UTC),
            )

    if operation == "probe":
        assert await client._session_appears_authenticated() is False
    else:
        with pytest.raises(
            SAPowerNetworksApiClientCommunicationError,
            match=network_error_type.__name__,
        ) as raised:
            await _make_request()

        assert isinstance(raised.value.__cause__, network_error_type)


@pytest.mark.asyncio
@pytest.mark.parametrize("authenticated", [False, True])
async def test_expired_password_requests_reauth_without_retry(
    *, authenticated: bool
) -> None:
    """The portal password-change page must stop sync without another login."""

    class _FakeResponse:
        status = 200

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def text(self) -> str:
            return (
                '<html lang="en-US"><head><title>Change Password</title></head></html>'
            )

    class _FakeSession:
        def __init__(self) -> None:
            self.calls = 0

        def request(self, method: str, *_args: Any, **_kwargs: Any) -> _FakeResponse:
            self.calls += 1
            assert method == "GET"
            assert self.calls == 1, "Password expiry must not trigger another login"
            return _FakeResponse()

    session = _FakeSession()
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=session,  # type: ignore[arg-type]
    )
    client._is_authenticated = authenticated

    with pytest.raises(
        SAPowerNetworksApiClientAuthenticationError,
        match=r"password.*expired.*customer portal",
    ):
        await client.get_nmi_assignments()

    assert session.calls == 1
    assert client._is_authenticated is False


@pytest.mark.asyncio
async def test_ensure_authenticated_reuses_existing_session(monkeypatch) -> None:
    """Ensure auth should skip login POST when shared session is already logged in."""
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=None,  # type: ignore[arg-type]
    )
    calls = {"probe": 0, "login": 0}

    async def _fake_probe() -> bool:
        calls["probe"] += 1
        return True

    async def _fake_login() -> None:
        calls["login"] += 1

    monkeypatch.setattr(client, "_session_appears_authenticated", _fake_probe)
    monkeypatch.setattr(client, "_perform_login", _fake_login)

    await client._ensure_authenticated()

    assert calls == {"probe": 1, "login": 0}
    assert client._is_authenticated is True


@pytest.mark.asyncio
async def test_ensure_authenticated_logs_in_when_session_not_authenticated(
    monkeypatch,
) -> None:
    """Ensure auth should fall back to login POST when no valid session exists."""
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=None,  # type: ignore[arg-type]
    )
    calls = {"probe": 0, "login": 0}

    async def _fake_probe() -> bool:
        calls["probe"] += 1
        return False

    async def _fake_login() -> None:
        calls["login"] += 1

    monkeypatch.setattr(client, "_session_appears_authenticated", _fake_probe)
    monkeypatch.setattr(client, "_perform_login", _fake_login)

    await client._ensure_authenticated()

    assert calls == {"probe": 1, "login": 1}
    assert client._is_authenticated is True


@pytest.mark.asyncio
async def test_data_from_method_retries_after_parse_failure(monkeypatch) -> None:
    """Remoting call should retry once with forced login after parse-level miss."""
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=None,  # type: ignore[arg-type]
    )
    ensure_calls: list[bool] = []
    resolve_calls = 0

    async def _fake_ensure_authenticated(*, force: bool = False) -> None:
        ensure_calls.append(force)

    async def _fake_resolve_method(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal resolve_calls
        resolve_calls += 1
        if resolve_calls == 1:
            msg = "No remoting data keys found"
            raise SAPowerNetworksApiClientParseError(msg)
        return object()

    async def _fake_invoke_rpc(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [{"result": []}]

    monkeypatch.setattr(client, "_ensure_authenticated", _fake_ensure_authenticated)
    monkeypatch.setattr(client, "resolve_method", _fake_resolve_method)
    monkeypatch.setattr(client, "invoke_rpc", _fake_invoke_rpc)

    payload = await client._data_from_method(
        path="apex/cadenergydashboard",
        method_name="getNmiAssignments",
        data=None,
    )

    assert payload == [{"result": []}]
    assert ensure_calls == [False, True]


@pytest.mark.asyncio
async def test_data_from_method_raises_after_forced_retry_failure(
    monkeypatch,
) -> None:
    """Remoting call should surface parse errors if forced retry still fails."""
    fake_secret = "synthetic-test-value"
    client = SAPowerNetworksApiClient(
        username="user@example.com",
        password=fake_secret,
        session=None,  # type: ignore[arg-type]
    )

    async def _fake_ensure_authenticated(*, force: bool = False) -> None:
        _ = force

    async def _always_fail_resolve(*_args: Any, **_kwargs: Any) -> Any:
        msg = "No remoting data keys found"
        raise SAPowerNetworksApiClientParseError(msg)

    monkeypatch.setattr(client, "_ensure_authenticated", _fake_ensure_authenticated)
    monkeypatch.setattr(client, "resolve_method", _always_fail_resolve)

    with pytest.raises(SAPowerNetworksApiClientParseError):
        await client._data_from_method(
            path="apex/cadenergydashboard",
            method_name="getNmiAssignments",
            data=None,
        )
