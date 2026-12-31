# ---- Chatbot Waiter backend image ----
# Python slim base. System libs are needed by WeasyPrint (PDF invoices) and by
# Docling's parsing stack. Everything else is plug-and-play.
FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000

# System dependencies:
#   - libpango/cairo/gdk-pixbuf: WeasyPrint HTML->PDF rendering
#   - libgl1/poppler-utils: Docling PDF parsing
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        libpango-1.0-0 libpangocairo-1.0-0 libgdk-pixbuf-2.0-0 \
        libcairo2 libffi-dev \
        poppler-utils libgl1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

# ---- JS build (minify admin scripts + widget) ----
# Install Node only for the build step; the final image keeps it small because
# node_modules are dev-only and the output goes into static/js/dist/.
RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm \
    && rm -rf /var/lib/apt/lists/*

COPY package.json package-lock.json* ./
COPY src ./src
COPY static ./static
COPY scripts ./scripts
COPY migrations ./migrations
# The application package is required by the uvicorn entrypoint.
COPY app ./app

RUN npm ci --include=dev && npm run build && npm prune --production

EXPOSE 8000

# Select the deployable surface with DINEOS_MODULE=customer|kitchen|manager|waiter|rooms.
# The default remains the combined app for the existing single-service deploy.
CMD ["sh", "-c", "case \"${DINEOS_MODULE:-combined}\" in customer) target=\"app.modules.customer.app:app\" ;; kitchen) target=\"app.modules.kitchen.app:app\" ;; manager) target=\"app.modules.manager.app:app\" ;; waiter) target=\"app.modules.waiter.app:app\" ;; rooms) target=\"app.modules.rooms.app:app\" ;; *) target=\"app.main:app\" ;; esac; exec uvicorn \"$target\" --host 0.0.0.0 --port \"${PORT:-8000}\""]
