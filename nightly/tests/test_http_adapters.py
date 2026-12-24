"""Adapter wire tests: real HTTP against a local stub (no network, no credentials).

These prove the request we actually send (path, headers, payload keys) and the
error mapping, which the pure-parser tests cannot cover.
"""
from __future__ import annotations

import json
import threading
import unittest
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from elig.config import DentalXChangeConfig, Office, OpenDentalConfig, ProviderConfig
from elig.models import Channel, ErrorKind, Patient
from elig.payers.dentalxchange import DentalXChangeAdapter
from elig.sources.open_dental import OpenDentalClient

DXC_BODY = {
    "status": {"code": 0, "description": "Success"},
    "transactionId": 42,
    "payer": {"name": "Delta Dental of MA", "id": "DDPS"},
    "subscriber": {
        "firstName": "NINA", "lastName": "ALVAREZ",
        "plan": {"subscriberId": "DD8842190", "coverageIndicator": "1",
                 "groupNumber": "GRP-114", "planName": "PPO Plus 1500",
                 "planDates": [{"effectiveDateFrom": "2026-01-01",
                                "effectiveDateTo": "2026-12-31"}]},
    },
    "benefitInformation": {"activeCoverage": [
        {"category": "Preventive", "coverageLevel": "Covered", "percent": "100"}]},
}


class Stub(BaseHTTPRequestHandler):
    """Tiny router. `seen` records (path, headers, body) for assertions."""
    seen: list = []
    routes: dict = {}

    def log_message(self, *a):  # silence
        pass

    def _reply(self, code: int, payload):
        raw = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _record(self, body=b""):
        Stub.seen.append({"method": self.command,
                          "path": urlparse(self.path).path,
                          "query": {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()},
                          "headers": {k.lower(): v for k, v in self.headers.items()},
                          "body": body.decode() if body else ""})

    def do_GET(self):
        self._record()
        path = urlparse(self.path).path
        for prefix, payload in Stub.routes.items():
            if path == prefix:
                return self._reply(*payload)
        return self._reply(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self._record(body)
        path = urlparse(self.path).path
        for prefix, payload in Stub.routes.items():
            if path == prefix:
                return self._reply(*payload)
        return self._reply(404, {"error": "not found"})


class StubServer:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        Stub.seen = []
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def dxc_office(url: str) -> Office:
    return Office(
        id="t", name="T",
        dentalxchange=DentalXChangeConfig(base_url=url, eligibility_path="/eligibility",
                                          username_env="T_DXC_USER",
                                          password_env="T_DXC_PASS", timeout_s=5),
        provider=ProviderConfig(npi="1234567890", tax_id="123456789", first_name="Dana",
                                last_name="Test", address1="1 Main", city="Springfield",
                                state="MA", zip_code="01103", phone="4135550100"),
    )


def patient(**kw) -> Patient:
    base = dict(first_name="Nina", last_name="Alvarez", dob=date(1988, 4, 12),
                payer="Delta Dental", payer_id="DDPS", member_id="DD8842190",
                group_no="GRP-114", appt_date=date(2026, 6, 1), office_id="t")
    base.update(kw)
    return Patient(**base)


class DxcWireTest(unittest.TestCase):
    def setUp(self):
        import os
        os.environ["T_DXC_USER"] = "api-user"
        os.environ["T_DXC_PASS"] = "api-pass"
        os.environ.pop("DXC_API_KEY", None)

    def test_posts_the_documented_payload_and_parses_the_answer(self):
        with StubServer() as srv:
            Stub.routes = {"/eligibility": (200, DXC_BODY)}
            adapter = DentalXChangeAdapter(dxc_office(srv.url))
            resp = adapter.check(patient())

        self.assertTrue(resp.ok, resp.error_message)
        self.assertEqual(resp.channel, Channel.API)
        call = Stub.seen[-1]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["path"], "/eligibility")
        self.assertEqual(call["headers"].get("username"), "api-user")
        self.assertEqual(call["headers"].get("password"), "api-pass")
        sent = json.loads(call["body"])
        self.assertEqual(sent["patient"]["memberId"], "DD8842190")
        self.assertEqual(sent["patient"]["dateOfBirth"], "1988-04-12")
        self.assertEqual(sent["patient"]["relationship"], "18")
        self.assertEqual(sent["payer"], {"name": "Delta Dental", "payerIdCode": "DDPS"})
        self.assertEqual(sent["provider"]["npi"], "1234567890")
        self.assertEqual(sent["provider"]["taxId"], "123456789")
        self.assertEqual(resp.data.echoed_member_id, "DD8842190")
        self.assertTrue(resp.data.active)

    def test_missing_member_id_is_not_sent(self):
        with StubServer() as srv:
            Stub.routes = {"/eligibility": (200, DXC_BODY)}
            adapter = DentalXChangeAdapter(dxc_office(srv.url))
            resp = adapter.check(patient(member_id=""))
        self.assertFalse(resp.ok)
        self.assertEqual(resp.error_kind, ErrorKind.INTERNAL)
        self.assertEqual(Stub.seen, [])

    def test_rate_limit_maps_to_its_own_kind(self):
        with StubServer() as srv:
            Stub.routes = {"/eligibility": (429, {})}
            resp = DentalXChangeAdapter(dxc_office(srv.url)).check(patient())
        self.assertEqual(resp.error_kind, ErrorKind.RATE_LIMITED)
        self.assertFalse(resp.retryable)

    def test_auth_error_maps_and_does_not_retry(self):
        with StubServer() as srv:
            Stub.routes = {"/eligibility": (401, {"messages": ["Unauthorized"]})}
            resp = DentalXChangeAdapter(dxc_office(srv.url)).check(patient())
        self.assertEqual(resp.error_kind, ErrorKind.AUTH_ERROR)
        self.assertFalse(resp.retryable)

    def test_5xx_is_retryable(self):
        with StubServer() as srv:
            Stub.routes = {"/eligibility": (503, {})}
            resp = DentalXChangeAdapter(dxc_office(srv.url)).check(patient())
        self.assertEqual(resp.error_kind, ErrorKind.HTTP_ERROR)
        self.assertTrue(resp.retryable)

    def test_subscriber_not_found_rejection(self):
        body = {"status": {"code": 1, "description": "Rejected"},
                "response": {"errors": [{"errorCode": "75",
                                         "errorMessage": "Subscriber not found"}]}}
        with StubServer() as srv:
            Stub.routes = {"/eligibility": (200, body)}
            resp = DentalXChangeAdapter(dxc_office(srv.url)).check(patient())
        self.assertEqual(resp.error_kind, ErrorKind.SUBSCRIBER_NOT_FOUND)
        self.assertFalse(resp.retryable)

    def test_200_with_html_body_is_unparsed(self):
        with StubServer() as srv:
            Stub.routes = {"/eligibility": (200, "<html>maintenance</html>")}
            resp = DentalXChangeAdapter(dxc_office(srv.url)).check(patient())
        self.assertEqual(resp.error_kind, ErrorKind.PARSE_ERROR)

    def test_timeout(self):
        office = dxc_office("http://127.0.0.1:9")  # discard port: connection refused
        resp = DentalXChangeAdapter(office).check(patient())
        self.assertIn(resp.error_kind, {ErrorKind.NETWORK, ErrorKind.TIMEOUT})


OD_PATIENT = {"PatNum": 1042, "FName": "Nina", "LName": "Alvarez", "Birthdate": "1988-04-12"}
OD_APT = [{"AptNum": 1, "PatNum": 1042, "AptStatus": "Scheduled",
           "AptDateTime": "2026-06-01 09:00:00"},
          {"AptNum": 2, "PatNum": 1042, "AptStatus": "Scheduled",
           "AptDateTime": "2026-06-02 14:00:00"},
          {"AptNum": 3, "PatNum": 9999, "AptStatus": "Broken",
           "AptDateTime": "2026-06-01 10:00:00"}]


class OpenDentalWireTest(unittest.TestCase):
    def office(self, url: str) -> Office:
        import os
        os.environ["T_OD_DEV"] = "dev-key"
        os.environ["T_OD_CUST"] = "cust-key"
        return Office(id="t", name="T",
                      open_dental=OpenDentalConfig(base_url=url, dev_key_env="T_OD_DEV",
                                                   cust_key_env="T_OD_CUST", timeout_s=5))

    def test_appointments_patients_insurance(self):
        routes = {
            "/appointments": (200, OD_APT),
            "/patients/1042": (200, OD_PATIENT),
            "/patplans": (200, [{"PatPlanNum": 1, "PatNum": 1042, "Ordinal": 1,
                                 "InsSubNum": 77, "PlanNum": 55}]),
            "/insurancesubs/77": (200, {"InsSubNum": 77, "SubscriberID": "DD8842190"}),
            "/insplans/55": (200, {"PlanNum": 55, "GroupNum": "GRP-114", "CarrierNum": 9}),
            "/carriers/9": (200, {"CarrierNum": 9, "CarrierName": "Delta Dental"}),
        }
        with StubServer() as srv:
            Stub.routes = routes
            client = OpenDentalClient(self.office(srv.url))
            patients = client.patients_for_window(date(2026, 6, 1), date(2026, 6, 3))

        self.assertEqual(len(patients), 1)          # 1042 only; broken appt + dup collapsed
        p = patients[0]
        self.assertEqual(p.first_name, "Nina")
        self.assertEqual(p.dob, date(1988, 4, 12))
        self.assertEqual(p.member_id, "DD8842190")
        self.assertEqual(p.group_no, "GRP-114")
        self.assertEqual(p.payer, "Delta Dental")
        self.assertEqual(p.external_id, "1042")
        self.assertEqual(p.source, "open_dental")
        self.assertEqual(p.appt_date, date(2026, 6, 1))

        headers = {c["path"]: c["headers"] for c in Stub.seen}
        self.assertEqual(headers["/appointments"]["authorization"], "ODFHIR dev-key/cust-key")
        apt_call = next(c for c in Stub.seen if c["path"] == "/appointments")
        self.assertEqual(apt_call["query"]["dateStart"], "2026-06-01")
        self.assertEqual(apt_call["query"]["dateEnd"], "2026-06-03")

    def test_forbidden_insurance_resource_degrades_to_blank_not_a_guess(self):
        routes = {
            "/appointments": (200, OD_APT[:1]),
            "/patients/1042": (200, OD_PATIENT),
            "/patplans": (403, {"error": "no permission"}),
            "/insurances": (403, {"error": "no permission"}),
        }
        with StubServer() as srv:
            Stub.routes = routes
            patients = OpenDentalClient(self.office(srv.url)).patients_for_window(
                date(2026, 6, 1), date(2026, 6, 3))
        self.assertEqual(len(patients), 1)
        self.assertEqual(patients[0].member_id, "")
        self.assertEqual(patients[0].payer, "")
        gaps = [g.value for g in patients[0].preflight_gaps()]
        self.assertIn("missing_member_id", gaps)
        self.assertIn("missing_payer", gaps)


if __name__ == "__main__":
    unittest.main()
