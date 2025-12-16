from __future__ import annotations

import argparse
import asyncio
from dotenv import load_dotenv

from config import load_settings
from models import LeadCriteria
from credential_pools import GoogleCustomSearchCredentialPool, ZeroBounceApiKeyPool
from pipeline import LeadGenerationPipelinePOC
from zerobounce_client import ZeroBounceClientWithRotation

def build_basic_criteria_from_prompt(user_prompt: str, target_count: int) -> LeadCriteria:
    """POC heuristic parser. Replace with LLM-based structured parsing later."""
    lower = user_prompt.lower()
    industry = None
    location = None

    if "food" in lower:
        industry = "food"
    if "gurugram" in lower or "gurgaon" in lower:
        location = "Gurugram, India"

    role_keywords = []
    if "role:" in lower:
        role_section = user_prompt.split("role:", 1)[-1]
        role_keywords = [r.strip() for r in role_section.split(",") if r.strip()]
    else:
        role_keywords = ["sales"]

    return LeadCriteria(industry=industry, location=location, role_keywords=role_keywords, target_count=target_count)

def main() -> None:
    load_dotenv()

    parser = argparse.ArgumentParser()
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--target", type=int, default=20)
    parser.add_argument("--output", default="leads.json")
    parser.add_argument("--state", default="run_state.json")
    args = parser.parse_args()

    settings, google_custom_search_pairs, zerobounce_api_keys = load_settings()

    # DEBUG: Add after load_settings()
    #print(f"\nDEBUG: Settings loaded successfully")
    #print(f"DEBUG: Found {len(google_custom_search_pairs)} Google API key pairs")
    #print(f"DEBUG: Found {len(zerobounce_api_keys)} ZeroBounce keys")

    if zerobounce_api_keys:
        print(f"DEBUG: ZeroBounce keys preview:")
        for i, key in enumerate(zerobounce_api_keys, 1):
            print(f"  Key {i}: {key[:15]}... (length: {len(key)})")
    else:
        print("DEBUG:NO ZeroBounce keys loaded!")

    if not google_custom_search_pairs:
        raise SystemExit("No Google CSE pairs found. Set GOOGLE_CUSTOM_SEARCH_API_KEY_1 and GOOGLE_CUSTOM_SEARCH_ENGINE_ID_1 (and more if needed).")
    if not zerobounce_api_keys:
        raise SystemExit("No ZeroBounce keys found. Set ZEROBOUNCE_API_KEY_1 (and more if needed).")

    google_custom_search_credential_pool = GoogleCustomSearchCredentialPool(google_custom_search_pairs)
    zerobounce_api_key_pool = ZeroBounceApiKeyPool(zerobounce_api_keys)

    # Optional: pre-filter invalid/out-of-credits keys by checking credits (fast and avoids bad-key temp blocks).
    # ZeroBounce getcredits returns -1 if key is invalid 
    zerobounce_client = ZeroBounceClientWithRotation(
        api_key_pool=zerobounce_api_key_pool,
        api_base_url=settings.zerobounce_api_base_url,
        http_timeout_seconds=settings.http_timeout_seconds,
    )

    #print(f"\nDEBUG: Starting ZeroBounce key validation...")
    valid_key_count = 0
    for index, key in enumerate(zerobounce_api_keys):
        #print(f"\nDEBUG: Checking key #{index + 1}...")
        #print(f"DEBUG:   Key preview: {key[:20]}...")
        try:
            credits = zerobounce_client.get_credit_balance(key)
            #print(f"DEBUG:   API Response - Credits: {credits}")
            
            if credits is None or credits < 0:
                #print(f"DEBUG:   Key #{index + 1} is INVALID (credits={credits})")
                zerobounce_api_key_pool.disable(index, "Invalid ZeroBounce API key (Credits=-1)")
            elif credits == 0:
                #print(f"DEBUG:   Key #{index + 1} has ZERO CREDITS")
                zerobounce_api_key_pool.disable(index, "ZeroBounce credits exhausted")
            else:
                #print(f"DEBUG:   Key #{index + 1} is VALID - {credits} credits available")
                valid_key_count += 1
        except Exception as e:
            #print(f"DEBUG:   Exception while checking key #{index + 1}:")
            #print(f"DEBUG:   Error type: {type(e).__name__}")
            #print(f"DEBUG:   Error message: {str(e)}")
            valid_key_count += 1

    #print(f"\nDEBUG: Validation complete - {valid_key_count}/{len(zerobounce_api_keys)} keys available")

    if not zerobounce_api_key_pool.has_any_available():
        raise SystemExit("All ZeroBounce keys appear invalid/exhausted.")

    criteria = build_basic_criteria_from_prompt(args.prompt, args.target)

    pipeline = LeadGenerationPipelinePOC(
        settings=settings,
        criteria=criteria,
        google_custom_search_credential_pool=google_custom_search_credential_pool,
        zerobounce_api_key_pool=zerobounce_api_key_pool,
    )

    leads = asyncio.run(pipeline.run(output_json_path=args.output, state_snapshot_path=args.state))
    confirmed = sum(1 for lead in leads if lead.status == "confirmed")
    print(f"Completed. total_leads={len(leads)} confirmed={confirmed} output={args.output} state={args.state}")

if __name__ == "__main__":
    main()




# valid_key_count = 0
# for index, key in enumerate(list(zerobounce_api_keys)):
#     try:
#         credits = zerobounce_client.get_credit_balance(key)
#         if credits is None or credits < 0:
#             zerobounce_api_key_pool.disable(index, "Invalid ZeroBounce API key (Credits=-1)")
#         elif credits == 0:
#             zerobounce_api_key_pool.disable(index, "ZeroBounce credits exhausted")
#         else:
#             valid_key_count += 1
#     except Exception:
#         valid_key_count += 1
