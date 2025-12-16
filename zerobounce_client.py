from __future__ import annotations

import requests
from typing import Any, Dict, Optional

from credential_pools import ZeroBounceApiKeyPool
from models import ZeroBounceValidationResult

class ZeroBounceClientWithRotation:
    """Validates emails via ZeroBounce with automatic key rotation."""

    def __init__(self, api_key_pool: ZeroBounceApiKeyPool, api_base_url: str, http_timeout_seconds: int) -> None:
        self.api_key_pool = api_key_pool
        self.api_base_url = api_base_url.rstrip("/")
        self.http_timeout_seconds = http_timeout_seconds

    def get_credit_balance(self, api_key: str) -> Optional[int]:
        # GET /v2/getcredits?api_key=... returns {"Credits": number} or -1 for invalid 
        url = f"{self.api_base_url}/v2/getcredits"

        #print(f"    DEBUG: Calling ZeroBounce API...")
        #print(f"    DEBUG: URL: {url}")
        #print(f"    DEBUG: API Key (first 20 chars): {api_key[:20]}...")

        try:
            response = requests.get(url, params={"api_key": api_key}, timeout=self.http_timeout_seconds)

            #print(f"    DEBUG: HTTP Status Code: {response.status_code}")
            #print(f"    DEBUG: Response Headers: {dict(response.headers)}")
            #print(f"    DEBUG: Response Text: {response.text}")

            response.raise_for_status()
            data: Dict[str, Any] = response.json()

            #print(f"    DEBUG: Parsed JSON: {data}")AS

            credits = data.get("Credits")
            if isinstance(credits, int):
                return credits
            if isinstance(credits, str):
                try:
                    return int(credits)
                except:
                    pass
            
            #print(f"    DEBUG: Credits field type: {type(credits)}")
            return None
    
        except requests.exceptions.RequestException as e:
            #print(f"    DEBUG: Request Exception: {type(e).__name__}: {str(e)}")
            return None
        except Exception as e:
            #print(f"    DEBUG: Other Exception: {type(e).__name__}: {str(e)}")
            return None
        

    def validate_email_address(self, email_address: str, point_of_entry_timeout_seconds: int, ip_address: Optional[str] = None) -> ZeroBounceValidationResult:
        attempt_count = 0
        last_exception: Optional[Exception] = None

        # We keep attempts bounded so we don't spam bad keys (ZeroBounce temp-blocks bad-key bursts) 
        while attempt_count < 10:
            credential = self.api_key_pool.acquire()
            if credential is None:
                if last_exception:
                    raise last_exception
                raise RuntimeError("No available ZeroBounce API keys (all exhausted or cooling down).")

            credential_index, api_key = credential
            attempt_count += 1

            url = f"{self.api_base_url}/v2/validate"
            parameters = {
                "api_key": api_key,
                "email": email_address,
                "timeout": point_of_entry_timeout_seconds,
            }
            if ip_address:
                parameters["ip_address"] = ip_address

            try:
                response = requests.get(url, params=parameters, timeout=self.http_timeout_seconds)

                # Some errors return 200 with {"error": "..."} per docs 
                data: Dict[str, Any] = {}
                try:
                    data = response.json()
                except Exception:
                    data = {}

                # Rate limit / shield / forbidden can be 403/429 etc. 
                if response.status_code in (403, 429):
                    error_message = f"ZeroBounce temporary block/rate-limit (HTTP {response.status_code})"
                    self.api_key_pool.cooldown(credential_index, 60.0, error_message)
                    last_exception = RuntimeError(error_message)
                    continue

                if response.status_code >= 400:
                    # treat as transient unless clearly auth-related
                    error_message = f"ZeroBounce HTTP {response.status_code}"
                    self.api_key_pool.cooldown(credential_index, 30.0, error_message)
                    last_exception = RuntimeError(error_message)
                    continue

                if isinstance(data, dict) and data.get("error"):
                    error_text = str(data.get("error"))
                    # invalid key or out of credits: disable immediately 
                    if "Invalid API Key" in error_text or "ran out of credits" in error_text:
                        self.api_key_pool.disable(credential_index, error_text)
                        last_exception = RuntimeError(error_text)
                        continue

                    # other API error: cooldown
                    self.api_key_pool.cooldown(credential_index, 30.0, error_text)
                    last_exception = RuntimeError(error_text)
                    continue

                validation_result = ZeroBounceValidationResult(
                    address=data.get("address"),
                    status=data.get("status"),
                    sub_status=data.get("sub_status"),
                    free_email=data.get("free_email"),
                    did_you_mean=data.get("did_you_mean"),
                    domain=data.get("domain"),
                    account=data.get("account"),
                    error=None,
                    raw_response=data,
                )

                self.api_key_pool.success(credential_index)
                return validation_result

            except requests.RequestException as request_exception:
                error_message = f"ZeroBounce network error: {request_exception}"
                self.api_key_pool.cooldown(credential_index, 15.0, error_message)
                last_exception = request_exception
                continue

        if last_exception:
            raise last_exception

        return ZeroBounceValidationResult(address=email_address, status="unknown", sub_status="exception_occurred", raw_response={})
