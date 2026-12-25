"""Names used in messages and labels. Override with environment variables."""

import os

NAME = os.getenv("BRAND_NAME", "Data")
SITE = os.getenv("PUBLIC_BASE_URL", "http://localhost:8080")
SITE_HOST = SITE.split("://", 1)[-1].split("/", 1)[0]
API = os.getenv("PUBLIC_API_URL", "http://localhost:8000")
EMAIL_FROM = os.getenv("EMAIL_FROM", "Data <noreply@localhost>")
EMAIL_REPLY_TO = os.getenv("EMAIL_REPLY_TO", EMAIL_FROM)
BULK_BUCKET = os.getenv("R2_BULK_BUCKET", "bulk")
