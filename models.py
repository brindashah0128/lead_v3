from __future__ import annotations

from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any, Literal

ZeroBounceEmailStatus = Literal[
    "valid",
    "invalid",
    "catch-all",
    "unknown",
    "spamtrap",
    "abuse",
    "do_not_mail",
]

class LeadCriteria(BaseModel):
    industry: Optional[str] = None
    location: Optional[str] = None
    role_keywords: List[str] = Field(default_factory=list)
    target_count: int = 20

class GoogleCustomSearchItem(BaseModel):
    title: Optional[str] = None
    link: Optional[str] = None
    displayLink: Optional[str] = None
    snippet: Optional[str] = None
    htmlSnippet: Optional[str] = None
    pagemap: Optional[Dict[str, Any]] = None

class CompanyState(BaseModel):
    company_domain: str
    seed_url: Optional[str] = None

    person_email_samples: List[str] = Field(default_factory=list)
    learned_email_patterns_ranked: List[str] = Field(default_factory=list)

    # store people candidates (metadata-only)
    people_candidates: List["PersonCandidate"] = Field(default_factory=list)

class PersonCandidate(BaseModel):
    full_name: str
    role_hint: Optional[str] = None
    source_title: Optional[str] = None
    source_snippet: Optional[str] = None
    source_url: Optional[str] = None

class ZeroBounceValidationResult(BaseModel):
    address: Optional[str] = None
    status: Optional[ZeroBounceEmailStatus] = None
    sub_status: Optional[str] = None

    free_email: Optional[bool] = None
    did_you_mean: Optional[str] = None
    domain: Optional[str] = None
    account: Optional[str] = None

    # The API can also return an error object/string
    error: Optional[str] = None

    raw_response: Dict[str, Any] = Field(default_factory=dict)

class Lead(BaseModel):
    company_domain: str
    person_name: str
    role_hint: Optional[str] = None

    email: Optional[str] = None
    verification: Optional[ZeroBounceValidationResult] = None

    status: Literal["confirmed", "probable", "rejected", "unverified"] = "unverified"
    confidence: float = 0.30
