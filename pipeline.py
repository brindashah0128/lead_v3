from __future__ import annotations

import asyncio
import json
import random
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

import requests

from config import POCSettings
from models import CompanyState, Lead, LeadCriteria, ZeroBounceValidationResult
from credential_pools import GoogleCustomSearchCredentialPool, ZeroBounceApiKeyPool
from google_custom_search_client import GoogleCustomSearchClientWithRotation
from zerobounce_client import ZeroBounceClientWithRotation
from text_extraction import (
    extract_company_domain_from_url,
    extract_person_emails_for_domain,
    extract_visible_text_from_html,
    extract_person_name_from_search_title_or_snippet,
)
from email_pattern_inference import (
    infer_ranked_email_patterns,
    generate_email_candidates_from_name,
)

@dataclass
class QueueJob:
    job_type: str
    payload: dict

class InMemoryPOCRunState:
    def __init__(self, criteria: LeadCriteria) -> None:
        self.criteria = criteria
        self.company_states_by_domain: Dict[str, CompanyState] = {}
        self.generated_leads: List[Lead] = []

        self.total_google_custom_search_requests: int = 0
        self.total_zerobounce_validations: int = 0

        self.seen_person_keys: Set[Tuple[str, str]] = set()  # (domain, full_name_lower)
        self.seen_email_candidates: Set[str] = set()

    def confirmed_lead_count(self) -> int:
        return sum(1 for lead in self.generated_leads if lead.status == "confirmed")

    def dump(self) -> dict:
        return {
            "criteria": self.criteria.model_dump(),
            "company_states_by_domain": {k: v.model_dump() for k, v in self.company_states_by_domain.items()},
            "generated_leads": [l.model_dump() for l in self.generated_leads],
            "total_google_custom_search_requests": self.total_google_custom_search_requests,
            "total_zerobounce_validations": self.total_zerobounce_validations,
        }

class LeadGenerationPipelinePOC:
    def __init__(
        self,
        settings: POCSettings,
        criteria: LeadCriteria,
        google_custom_search_credential_pool: GoogleCustomSearchCredentialPool,
        zerobounce_api_key_pool: ZeroBounceApiKeyPool,
    ) -> None:
        self.settings = settings
        self.state = InMemoryPOCRunState(criteria)

        self.google_custom_search_client = GoogleCustomSearchClientWithRotation(
            credential_pool=google_custom_search_credential_pool,
            http_timeout_seconds=settings.http_timeout_seconds,
        )
        self.zerobounce_client = ZeroBounceClientWithRotation(
            api_key_pool=zerobounce_api_key_pool,
            api_base_url=settings.zerobounce_api_base_url,
            http_timeout_seconds=settings.http_timeout_seconds,
        )

        self.job_queue: asyncio.Queue[QueueJob] = asyncio.Queue()
        self.should_stop: bool = False

    def _respect_google_request_budget(self) -> bool:
        return self.state.total_google_custom_search_requests < self.settings.maximum_google_custom_search_requests

    def _respect_zerobounce_budget(self) -> bool:
        return self.state.total_zerobounce_validations < self.settings.maximum_zerobounce_validations

    def _should_stop_due_to_target(self) -> bool:
        return self.state.confirmed_lead_count() >= self.state.criteria.target_count

    def _basic_sleep_with_jitter(self, base_seconds: float) -> None:
        time.sleep(base_seconds + random.uniform(0.0, 0.15))

    def build_company_discovery_queries(self) -> List[str]:
        criteria = self.state.criteria
        base_terms = " ".join([t for t in [criteria.industry, criteria.location] if t])
        # Multiple variants because the API caps at 100 results per query and max num=10 
        return [
            f"{base_terms} companies",
            f"{base_terms} corporate office contact email",
            f"{base_terms} headquarters address email",
        ]

    def build_company_email_harvest_queries(self, company_domain: str) -> List[str]:
        return [
            f'site:{company_domain} "@{company_domain}"',
            f'site:{company_domain} (team OR leadership OR management OR investors OR media OR contact) "@{company_domain}"',
            f'site:{company_domain} ("Email:" OR "mailto:") "@{company_domain}"',
        ]

    def build_people_discovery_queries(self, company_domain: str) -> List[str]:
        criteria = self.state.criteria
        if criteria.role_keywords:
            role_query = " OR ".join(criteria.role_keywords)
        else:
            role_query = "sales"

        return [
            f'site:linkedin.com "{company_domain}" ({role_query})',
            f'"{company_domain}" ({role_query}) "@{company_domain}"',
        ]

    def fetch_same_domain_html_text(self, url: str, company_domain: str) -> str:
        if not url:
            return ""
        if company_domain not in url:
            return ""
        try:
            response = requests.get(
                url,
                timeout=self.settings.http_timeout_seconds,
                headers={"User-Agent": self.settings.http_user_agent},
            )
            content_type = (response.headers.get("Content-Type") or "").lower()
            if "text/html" not in content_type and "application/xhtml" not in content_type:
                return ""
            response.raise_for_status()
            return extract_visible_text_from_html(response.text)
        except Exception:
            return ""

    async def enqueue_initial_jobs(self) -> None:
        for query in self.build_company_discovery_queries():
            await self.job_queue.put(QueueJob(job_type="company_discovery", payload={"query": query}))

    async def handle_company_discovery_job(self, query: str) -> None:
        if not self._respect_google_request_budget():
            return
        if len(self.state.company_states_by_domain) >= self.settings.maximum_company_domains_to_process:
            return

        # NEW: Only fetch enough companies for the target
        # Rule: 2-3 companies per lead needed (some won't have patterns)
        companies_needed = (self.state.criteria.target_count * 3) - len(self.state.company_states_by_domain)
        if companies_needed <= 0:
            return
        
        print(f"\n Searching: '{query}'")
        print(f"   Need ~{companies_needed} companies for {self.state.criteria.target_count} leads")

        # Only search first page initially (start_index=1, 10 results)
        items = self.google_custom_search_client.search(
            query=query,
            start_index=1,
            number_of_results=10,
        )
        self.state.total_google_custom_search_requests += 1
        
        if not items:
            print(f"No results found")
            return
        
        print(f"Found {len(items)} results (page 1)")
        
        companies_added = 0
        for item in items:
            if not item.link:
                continue
            company_domain = extract_company_domain_from_url(item.link)
            if not company_domain:
                continue
            if company_domain not in self.state.company_states_by_domain:
                self.state.company_states_by_domain[company_domain] = CompanyState(
                    company_domain=company_domain,
                    seed_url=item.link,
                )
                companies_added += 1
                print(f"Company #{len(self.state.company_states_by_domain)}: {company_domain}")
                await self.job_queue.put(QueueJob(job_type="company_email_harvest", payload={"company_domain": company_domain}))
                
                if len(self.state.company_states_by_domain) >= self.settings.maximum_company_domains_to_process:
                    break
        
        print(f"Total companies so far: {len(self.state.company_states_by_domain)}")

    # async def handle_company_discovery_job(self, query: str) -> None:
    #     if not self._respect_google_request_budget():
    #         return
    #     if len(self.state.company_states_by_domain) >= self.settings.maximum_company_domains_to_process:
    #         return

    #     for start_index in range(1, 100, 10):
    #         if not self._respect_google_request_budget():
    #             break
    #         if len(self.state.company_states_by_domain) >= self.settings.maximum_company_domains_to_process:
    #             break

    #         items = self.google_custom_search_client.search(
    #             query=query,
    #             start_index=start_index,
    #             number_of_results=self.settings.google_custom_search_results_per_page,
    #         )
    #         self.state.total_google_custom_search_requests += 1
    #         print(f"Google search #{self.state.total_google_custom_search_requests}: Found {len(items)} results")

    #         if not items:
    #             break

    #         for item in items:
    #             if not item.link:
    #                 continue
    #             company_domain = extract_company_domain_from_url(item.link)
    #             if not company_domain:
    #                 continue
    #             if company_domain not in self.state.company_states_by_domain:
    #                 self.state.company_states_by_domain[company_domain] = CompanyState(
    #                     company_domain=company_domain,
    #                     seed_url=item.link,
    #                 )
    #                 print(f"New company found: {company_domain}")
    #                 await self.job_queue.put(QueueJob(job_type="company_email_harvest", payload={"company_domain": company_domain}))

    #         await asyncio.sleep(0.15)

    async def fetch_more_companies_if_needed(self) -> None:
        """Check if we need more companies to reach target, and fetch page 2 if needed"""
        
        # Check current progress
        confirmed = self.state.confirmed_lead_count()
        companies_with_patterns = sum(1 for c in self.state.company_states_by_domain.values() 
                                    if c.learned_email_patterns_ranked)
        
        # If we're close to target or have enough companies, don't fetch more
        if confirmed >= self.state.criteria.target_count * 0.7:  # 70% of target
            return
        
        if companies_with_patterns >= self.state.criteria.target_count * 2:  # 2x companies than target
            return
        
        # If not enough companies found initially, search page 2
        print(f"\nNot enough leads yet ({confirmed}/{self.state.criteria.target_count})")
        print(f"   Searching deeper (page 2)...")
        
        for query in self.build_company_discovery_queries():
            if len(self.state.company_states_by_domain) >= self.settings.maximum_company_domains_to_process:
                break
            
            # Fetch page 2 (start_index=11)
            items = self.google_custom_search_client.search(
                query=query,
                start_index=11,
                number_of_results=10,
            )
            self.state.total_google_custom_search_requests += 1
            
            if not items:
                continue
            
            print(f"Found {len(items)} more results (page 2)")
            
            for item in items:
                if not item.link:
                    continue
                company_domain = extract_company_domain_from_url(item.link)
                if not company_domain or company_domain in self.state.company_states_by_domain:
                    continue
                
                self.state.company_states_by_domain[company_domain] = CompanyState(
                    company_domain=company_domain,
                    seed_url=item.link,
                )
                print(f"Additional company: {company_domain}")
                await self.job_queue.put(QueueJob(job_type="company_email_harvest", payload={"company_domain": company_domain}))
    
    async def handle_company_email_harvest_job(self, company_domain: str) -> None:
        print(f"\n Learning email pattern for: {company_domain}")
        company_state = self.state.company_states_by_domain.get(company_domain)
        
        if not company_state:
            return
        if not self._respect_google_request_budget():
            return

        person_email_samples: List[str] = []

        for query in self.build_company_email_harvest_queries(company_domain):
            # for start_index in range(1, 100, 10):
            if not self._respect_google_request_budget():
                break

            items = self.google_custom_search_client.search(
                 query=query,
                 start_index=1,
                 number_of_results=10,
                 # number_of_results=self.settings.google_custom_search_results_per_page,
            )
            self.state.total_google_custom_search_requests += 1
            if not items:
                # break
                continue

            for item in items:
                snippet_text = (item.snippet or "") + " " + (item.htmlSnippet or "")
                person_email_samples.extend(extract_person_emails_for_domain(snippet_text, company_domain))

                # If we still don't have enough, fetch the page (same-domain only) and extract again.
                if item.link and len(set(person_email_samples)) < 3:
                    page_text = self.fetch_same_domain_html_text(item.link, company_domain)
                    if page_text:
                        person_email_samples.extend(extract_person_emails_for_domain(page_text, company_domain))

            if len(set(person_email_samples)) >= 3:
                break

            await asyncio.sleep(0.05)

            # if len(set(person_email_samples)) >= 3:
            #     break

        # Store unique samples (limit to 20)
        unique_samples = []
        seen = set()
        for email in person_email_samples:
            if email not in seen:
                seen.add(email)
                unique_samples.append(email)

        company_state.person_email_samples = unique_samples[:20]

        # Infer patterns only if >=2 personal emails found
        if len(company_state.person_email_samples) >= 2:
            company_state.learned_email_patterns_ranked = infer_ranked_email_patterns(company_state.person_email_samples)
            print(f"Pattern learned: {company_state.learned_email_patterns_ranked}")

        # Enqueue people discovery only if we inferred patterns
        if company_state.learned_email_patterns_ranked:
            await self.job_queue.put(QueueJob(job_type="people_discovery", payload={"company_domain": company_domain}))

    async def handle_people_discovery_job(self, company_domain: str) -> None:
        print(f"\n Finding people at: {company_domain}")
        company_state = self.state.company_states_by_domain.get(company_domain)
        if not company_state or not company_state.learned_email_patterns_ranked:
            return
        if not self._respect_google_request_budget():
            return

        for query in self.build_people_discovery_queries(company_domain):
            # for start_index in range(1, 100, 10):
                if not self._respect_google_request_budget():
                    break
                if len(company_state.people_candidates) >= self.settings.maximum_people_candidates_per_company_domain:
                    break

                items = self.google_custom_search_client.search(
                    query=query,
                    start_index=1,
                    number_of_results=10,
                    # number_of_results=self.settings.google_custom_search_results_per_page,
                )
                self.state.total_google_custom_search_requests += 1
                if not items:
                    # break
                    continue
                        
                for item in items:
                    extracted_people = extract_person_name_from_search_title_or_snippet(item.title or "", item.snippet or "")
                    for full_name, role_hint in extracted_people:
                        person_key = (company_domain, full_name.lower())
                        if person_key in self.state.seen_person_keys:
                            continue
                        self.state.seen_person_keys.add(person_key)

                        company_state.people_candidates.append({
                            "full_name": full_name,
                            "role_hint": role_hint,
                            "source_title": item.title,
                            "source_snippet": item.snippet,
                            "source_url": item.link,
                        })
                        print(f" Found: {full_name} ({role_hint or 'Unknown role'})")

                        await self.job_queue.put(QueueJob(
                            job_type="verify_person_email_candidates",
                            payload={"company_domain": company_domain, "full_name": full_name, "role_hint": role_hint},
                        ))

                await asyncio.sleep(0.05)

    def _classify_lead_from_zerobounce_result(self, validation_result: ZeroBounceValidationResult) -> Tuple[str, float]:
        status = validation_result.status or "unknown"
        sub_status = (validation_result.sub_status or "").lower()

        if status == "valid":
            return ("confirmed", 0.90)

        if status in ("invalid", "spamtrap", "abuse", "do_not_mail"):
            return ("rejected", 0.05)

        # catch-all / accept_all cannot confirm mailbox
        if status == "catch-all" or sub_status == "accept_all":
            return ("probable", 0.55)

        # unknown: treat as unverified (could retry in future)
        return ("unverified", 0.35)

    async def handle_verify_person_email_candidates_job(self, company_domain: str, full_name: str, role_hint: Optional[str]) -> None:
        print(f"\nVerifying emails for: {full_name} @ {company_domain}")
        if self._should_stop_due_to_target():
            self.should_stop = True
            return
        if not self._respect_zerobounce_budget():
            return

        company_state = self.state.company_states_by_domain.get(company_domain)
        if not company_state or not company_state.learned_email_patterns_ranked:
            return

        candidate_emails = generate_email_candidates_from_name(
            full_name=full_name,
            company_domain=company_domain,
            ranked_patterns=company_state.learned_email_patterns_ranked,
            maximum_candidates=10,
        )

        best_lead = Lead(
            company_domain=company_domain,
            person_name=full_name,
            role_hint=role_hint,
            email=None,
            verification=None,
            status="unverified",
            confidence=0.30,
        )

        for candidate_email, pattern_used in candidate_emails:
            if not self._respect_zerobounce_budget():
                break
            if candidate_email in self.state.seen_email_candidates:
                continue

            try:
                validation_result = self.zerobounce_client.validate_email_address(
                    email_address=candidate_email,
                    point_of_entry_timeout_seconds=self.settings.zerobounce_point_of_entry_timeout_seconds,
                )
                self.state.total_zerobounce_validations += 1
                print(f" Testing: {candidate_email} → Status: {validation_result.status}")
            except Exception:
                # if ZeroBounce is fully unavailable, stop trying more candidates for now
                break

            lead_status, confidence = self._classify_lead_from_zerobounce_result(validation_result)

            if lead_status == "confirmed":
                print(f"  ✅ CONFIRMED: {candidate_email}")
                best_lead.email = candidate_email
                best_lead.verification = validation_result
                best_lead.status = "confirmed"
                best_lead.confidence = confidence
                self.state.seen_email_candidates.add(candidate_email)
                break

            if lead_status == "probable" and best_lead.status != "confirmed":
                best_lead.email = candidate_email
                best_lead.verification = validation_result
                best_lead.status = "probable"
                best_lead.confidence = confidence

            # rejected/unverified: keep searching other candidates

            self._basic_sleep_with_jitter(0.10)

        if best_lead.email:
            self.state.generated_leads.append(best_lead)

    async def run(self, output_json_path: str, state_snapshot_path: str) -> List[Lead]:
        await self.enqueue_initial_jobs()
            
        print(f"\nPipeline started!")
        print(f"   Target: {self.state.criteria.target_count} leads")
        print(f"   Budget: {self.settings.maximum_google_custom_search_requests} Google searches, {self.settings.maximum_zerobounce_validations} verifications")
        # print(f"\n" + "="*60)

        # job_count = 0
        while not self.should_stop:
            if self._should_stop_due_to_target():
                print(f"\nTARGET REACHED! {self.state.confirmed_lead_count()}/{self.state.criteria.target_count} confirmed leads")
                self.should_stop = True
                break

            try:
                  job = await asyncio.wait_for(self.job_queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                # Queue empty - check if we need more companies
                if self.state.confirmed_lead_count() < self.state.criteria.target_count:
                    await self.fetch_more_companies_if_needed()
                    
                    # Try to get job again after fetching more
                    try:
                        job = await asyncio.wait_for(self.job_queue.get(), timeout=1.0)
                    except asyncio.TimeoutError:
                        break
                else:
                    break

            # try:
            #     job = await asyncio.wait_for(self.job_queue.get(), timeout=1.0)
            # except asyncio.TimeoutError:
            #     print(f"\nQueue empty, finishing up...")
            #     break

            # job_count += 1
            # if job_count % 5 == 0:
            #     print(f"\nProgress: Jobs processed: {job_count} | Confirmed leads: {self.state.confirmed_lead_count()}/{self.state.criteria.target_count}")

            try:
                job_type = job.job_type
                payload = job.payload

                if job_type == "company_discovery":
                    await self.handle_company_discovery_job(payload["query"])
                elif job_type == "company_email_harvest":
                    await self.handle_company_email_harvest_job(payload["company_domain"])
                elif job_type == "people_discovery":
                    await self.handle_people_discovery_job(payload["company_domain"])
                elif job_type == "verify_person_email_candidates":
                    await self.handle_verify_person_email_candidates_job(
                        company_domain=payload["company_domain"],
                        full_name=payload["full_name"],
                        role_hint=payload.get("role_hint"),
                    )
            finally:
                self.job_queue.task_done()

            # Terminate if no credentials or budgets
            if not self._respect_google_request_budget() and not self._respect_zerobounce_budget():
                self.should_stop = True

        # Write outputs
        with open(output_json_path, "w", encoding="utf-8") as f:
            json.dump([lead.model_dump() for lead in self.state.generated_leads], f, ensure_ascii=False, indent=2)

        with open(state_snapshot_path, "w", encoding="utf-8") as f:
            json.dump(self.state.dump(), f, ensure_ascii=False, indent=2)

        return self.state.generated_leads
