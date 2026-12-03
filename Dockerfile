FROM python:3.13.1-slim AS build
WORKDIR /build
COPY requirements.lock .
RUN python -m pip install --no-cache-dir setuptools==84.0.0 wheel==0.48.0 packaging==26.3 \
    && python -m pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.lock
COPY pyproject.toml README.md MANIFEST.in ./
COPY src ./src
RUN python -m pip wheel --no-cache-dir --no-build-isolation --no-deps --wheel-dir /wheels .

FROM python:3.13.1-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY --from=build /wheels /wheels
RUN python -m pip install --no-cache-dir --no-index --find-links=/wheels school-lab \
    && python -m pip check \
    && rm -rf /wheels \
    && useradd --uid 10001 --create-home app
COPY alembic.ini ./
COPY migrations ./migrations
COPY data/assignments.json ./data/assignments.json
USER 10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "school_lab.interfaces.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log"]
