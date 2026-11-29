# Process types for the Sovereign service. Parsed by infra's checked-in Python
# helper and usable by nixpacks/any Procfile-aware runner. Stateless: a single
# web process, no Celery/scheduler/worker (unlike the main app).
# --limit-concurrency must not exceed app.main._MAX_CONCURRENT_BODY_READS: the
# single 1 GiB replica answers 503 past it instead of accepting more bodies.
web: uvicorn app.main:app --host 0.0.0.0 --port 8000 --limit-concurrency 8
