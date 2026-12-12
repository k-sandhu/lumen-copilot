"""Bounded, goal-directed web import package (spec 0054, #958)."""

from app.services.web_import.crawler import BoundedWebCrawler, RobotsPolicyCache
from app.services.web_import.fetcher import (
    ContentTypeNotAllowedError,
    DomainBlockedError,
    FetchedResource,
    PageSizeExceededError,
    TotalBudgetExceededError,
    WebImportFetchError,
    fetch_bounded_resource,
)
from app.services.web_import.service import WebImportService

__all__ = [
    "BoundedWebCrawler",
    "ContentTypeNotAllowedError",
    "DomainBlockedError",
    "FetchedResource",
    "PageSizeExceededError",
    "RobotsPolicyCache",
    "TotalBudgetExceededError",
    "WebImportFetchError",
    "WebImportService",
    "fetch_bounded_resource",
]
