FROM python:3.13-slim

WORKDIR /app

# Dependencies first: this layer is cached until requirements.txt changes
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Then the code
COPY . .

# Don't run as root (after COPY)
RUN useradd --create-home appuser
USER appuser

EXPOSE 8000

# fastapi dev = local (reload); fastapi run = production mode
CMD ["fastapi", "run", "main.py", "--port", "8000"]
