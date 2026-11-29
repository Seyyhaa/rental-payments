import os

os.environ.setdefault("SERVICE_NAME", "payments")
os.environ.setdefault(
    "DATABASE_URL", "postgresql+psycopg://test:test@localhost/payments_db"
)
