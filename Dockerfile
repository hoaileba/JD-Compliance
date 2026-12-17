FROM python:3.12-slim
WORKDIR /srv
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY utils ./utils
COPY stress_test ./stress_test
COPY tests ./tests
COPY policies ./policies
COPY data/eval_ids.json data/demo_posting.json data/router_history_dev.json ./data/
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
