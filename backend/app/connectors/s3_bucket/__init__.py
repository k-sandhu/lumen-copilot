"""Cloud Object Storage (S3 / GCS / R2 / MinIO / Azure Blob) connector package.

Issue #1161, ADR-0019. Auto-discovered by the registry via the module-level
``CONNECTOR`` sentinel (ADR-0008 §3) — no registry edit. The single module
boundary that talks to external cloud object-storage buckets (ADR-0004):
plain ``httpx`` S3-compatible REST (ListObjectsV2 / GetObject / GetObjectTagging)
and Azure Blob REST over the framework's ``run.http`` client, SSRF-guarded via
:mod:`app.net.egress` with no vendor SDK leaking upward.
"""

from app.connectors.s3_bucket.connector import S3BucketConnector

CONNECTOR = S3BucketConnector

__all__ = ("CONNECTOR", "S3BucketConnector")
