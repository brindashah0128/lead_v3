from __future__ import annotations

import json
import time
import requests
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from models import GoogleCustomSearchItem
from credential_pools import GoogleCustomSearchCredentialPool

GOOGLE_CUSTOM_SEARCH_ENDPOINT_URL = "https://www.googleapis.com/customsearch/v1"

@dataclass
class GoogleCustomSearchErrorClassification:
    is_permanent: bool
    should_cooldown: bool
    cooldown_seconds: float
    human_message: str

def _classify_google_custom_search_error(http_status_code: int, response_json: Optional[Dict[str, Any]]) -> GoogleCustomSearchErrorClassification:
    """Best-effort classification based on common Google API error shapes."""
    # Default transient
    if response_json is None:
        return GoogleCustomSearchErrorClassification(
            is_permanent=False,
            should_cooldown=True,
            cooldown_seconds=30.0,
            human_message=f"HTTP {http_status_code} with non-JSON error body",
        )

    error_container = response_json.get("error") or {}
    message = error_container.get("message") or response_json.get("message") or "Unknown error"
    errors = error_container.get("errors") or []
    reason = None
    if errors and isinstance(errors, list):
        reason = errors[0].get("reason")

    # Quota / rate-limit reasons often include:
    # dailyLimitExceeded, quotaExceeded, userRateLimitExceeded, rateLimitExceeded
    # We'll cooldown on those.
    if http_status_code in (429,):
        return GoogleCustomSearchErrorClassification(
            is_permanent=False,
            should_cooldown=True,
            cooldown_seconds=60.0,
            human_message=f"Rate limited (HTTP 429): {message}",
        )

    if http_status_code == 403:
        if reason in ("dailyLimitExceeded", "quotaExceeded"):
            return GoogleCustomSearchErrorClassification(
                is_permanent=False,
                should_cooldown=True,
                cooldown_seconds=6 * 60 * 60,  # 6h cooldown in POC
                human_message=f"Quota/daily limit exceeded: {reason} {message}",
            )
        if reason in ("userRateLimitExceeded", "rateLimitExceeded"):
            return GoogleCustomSearchErrorClassification(
                is_permanent=False,
                should_cooldown=True,
                cooldown_seconds=120.0,
                human_message=f"Rate limit exceeded: {reason} {message}",
            )
        # permissions errors: treat as permanent
        return GoogleCustomSearchErrorClassification(
            is_permanent=True,
            should_cooldown=False,
            cooldown_seconds=0.0,
            human_message=f"Forbidden/permission issue (HTTP 403): {reason or ''} {message}",
        )

    if http_status_code == 400:
        # Usually invalid request or invalid CX: permanent unless you change parameters
        return GoogleCustomSearchErrorClassification(
            is_permanent=True,
            should_cooldown=False,
            cooldown_seconds=0.0,
            human_message=f"Bad request (HTTP 400): {reason or ''} {message}",
        )

    if http_status_code in (401,):
        return GoogleCustomSearchErrorClassification(
            is_permanent=True,
            should_cooldown=False,
            cooldown_seconds=0.0,
            human_message=f"Unauthorized (HTTP 401): {message}",
        )

    return GoogleCustomSearchErrorClassification(
        is_permanent=False,
        should_cooldown=True,
        cooldown_seconds=30.0,
        human_message=f"HTTP {http_status_code}: {reason or ''} {message}",
    )

class GoogleCustomSearchClientWithRotation:
    def __init__(self, credential_pool: GoogleCustomSearchCredentialPool, http_timeout_seconds: int) -> None:
        self.credential_pool = credential_pool
        self.http_timeout_seconds = http_timeout_seconds

    def search(self, query: str, start_index: int, number_of_results: int) -> List[GoogleCustomSearchItem]:
        # Enforce API constraints: num <= 10; start + num <= 100
        number_of_results = max(1, min(10, number_of_results))
        if start_index < 1:
            start_index = 1
        if start_index + number_of_results > 100:
            return []

        attempt_count = 0
        last_exception: Optional[Exception] = None

        while attempt_count < 10:
            credential = self.credential_pool.acquire()
            if credential is None:
                if last_exception:
                    raise last_exception
                raise RuntimeError("No available Google Custom Search credentials (all exhausted or cooling down).")

            credential_index, google_api_key, google_custom_search_engine_identifier = credential
            attempt_count += 1

            parameters = {
                "key": google_api_key,
                "cx": google_custom_search_engine_identifier,
                "q": query,
                "start": start_index,
                "num": number_of_results,
            }

            try:
                response = requests.get(
                    GOOGLE_CUSTOM_SEARCH_ENDPOINT_URL,
                    params=parameters,
                    timeout=self.http_timeout_seconds,
                )

                if response.status_code >= 400:
                    response_json = None
                    try:
                        response_json = response.json()
                    except Exception:
                        response_json = None

                    classification = _classify_google_custom_search_error(response.status_code, response_json)

                    if classification.is_permanent:
                        self.credential_pool.disable(credential_index, classification.human_message)
                    elif classification.should_cooldown:
                        self.credential_pool.cooldown(credential_index, classification.cooldown_seconds, classification.human_message)

                    last_exception = RuntimeError(classification.human_message)
                    continue

                response_json = response.json()
                items = response_json.get("items", []) or []
                parsed_items = [GoogleCustomSearchItem(**item) for item in items]

                self.credential_pool.success(credential_index)
                return parsed_items

            except requests.RequestException as request_exception:
                # transient network error: cooldown briefly and rotate
                error_message = f"Network error: {request_exception}"
                self.credential_pool.cooldown(credential_index, 15.0, error_message)
                last_exception = request_exception
                continue

        if last_exception:
            raise last_exception
        return []
