# Orlint Verification Engine -- the FastAPI app image.
#
# Slim, not alpine: FastAPI/uvicorn's C-extension deps (uvloop, httptools)
# have prebuilt wheels for slim's glibc but not always for musl, and this
# image never needs to be minimal in the way Reacher's own multi-stage
# build does (ARCHITECTURE.md SS13 -- that one bundles headless Chrome,
# this one is a plain Python API server).
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
