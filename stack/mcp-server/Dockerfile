FROM python:3.12-alpine

# Install system dependencies required by psycopg[binary]
RUN apk add --no-cache gcc musl-dev libpq-dev

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py .

EXPOSE 8000
CMD ["python", "-u", "server.py"]
