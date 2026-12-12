# Browser tests (tests/browser/run.sh): Playwright + Google Chrome, which has H.264 (Playwright's Chromium does not).
FROM mcr.microsoft.com/playwright/python:v1.48.0-jammy
RUN pip install -q playwright==1.48.0 && python -m playwright install --with-deps chrome
