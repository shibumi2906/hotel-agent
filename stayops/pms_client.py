from datetime import UTC, datetime

import httpx
from pydantic import ValidationError

from stayops.contracts import Availability, ExtensionOutcome, ExtensionWrite, Problem, Quote, Reservation


class PmsClient:
    def __init__(self, client: httpx.Client, token: str):
        self.client = client
        self.token = token

    def request(self, method, path, hotel_id, schema, *, missing=None, **kwargs):
        try:
            response = self.client.request(
                method, path,
                headers={"Authorization": f"Bearer {self.token}", "X-Hotel-Id": hotel_id},
                **kwargs,
            )
            if missing and response.status_code == 404 and response.json().get("code") == missing:
                return None
            if response.status_code == 409:
                body = response.json()
                if isinstance(body, dict) and body.get("code") in {
                    "stay_not_active", "checkout_date_changed", "no_availability"
                }:
                    raise Problem(409, body["code"])
            if response.status_code == 422:
                raise Problem(422, "invalid_date_range")
            response.raise_for_status()
            result = schema.model_validate_json(response.content)
        except (httpx.HTTPError, ValidationError, ValueError, AttributeError):
            raise Problem(503, "pms_unavailable") from None
        if result.hotel_id != hotel_id:
            raise Problem(503, "pms_unavailable")
        return result

    def extension_result(self, hotel_id, operation_id, quote, *, apply=False, abort=False):
        path = f"/v1/extensions/{operation_id}"
        if apply:
            payload = ExtensionWrite(quote=quote, abort=abort)
            result = self.request("PUT", path, hotel_id, ExtensionOutcome, json=payload.model_dump(mode="json"))
        else:
            result = self.request("GET", path, hotel_id, ExtensionOutcome, missing="extension_operation_not_found")
        if result is not None and (result.operation_id != operation_id or result.quote != quote):
            raise Problem(503, "pms_unavailable")
        return result

    def reservation(self, hotel_id, reservation_id, *, timeout=None):
        options = {} if timeout is None else {"timeout": timeout}
        result = self.request("GET", f"/v1/reservations/{reservation_id}", hotel_id, Reservation, **options)
        if result.id != reservation_id:
            raise Problem(503, "pms_unavailable")
        return result

    def availability(self, hotel_id, start, end):
        result = self.request(
            "GET", "/v1/availability", hotel_id, Availability,
            params={"start_date": start.isoformat(), "end_date": end.isoformat()},
        )
        if (result.start_date, result.end_date) != (start, end):
            raise Problem(503, "pms_unavailable")
        return result

    def quote(self, hotel_id, payload, *, timeout=None):
        options = {} if timeout is None else {"timeout": timeout}
        result = self.request(
            "POST", "/v1/extension-quotes", hotel_id, Quote, json=payload.model_dump(mode="json"), **options,
        )
        if (
            (result.reservation_id, result.start_date, result.end_date)
            != (payload.reservation_id, payload.start_date, payload.end_date)
            or result.expires_at.tzinfo is None
            or result.expires_at <= datetime.now(UTC)
        ):
            raise Problem(503, "pms_unavailable")
        return result

