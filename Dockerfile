# One image, two roles: the API (default command) and the outbox worker (command override in ECS).
FROM python:3.11-slim
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir . && useradd --uid 10001 --no-create-home app
USER 10001
EXPOSE 8000
CMD ["uvicorn", "orderproof.api:app", "--host", "0.0.0.0", "--port", "8000"]
