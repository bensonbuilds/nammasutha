# NammaSutha

NammaSutha is a lightweight civic-information web app for Bengaluru. It serves the responsive web interface and its server-side data routes from one Python service.

## Run locally

Create a `.env` file beside `server.py` with the private keys required for live data:

```text
GOOGLE_DATA_API_KEY=...
GOOGLE_MAPS_BROWSER_KEY=...
X_BEARER_TOKEN=...
```

Then run:

```bash
python3 server.py
```

Open `http://localhost:8000`. The root URL serves the app. `GET /healthz` returns a simple health response for a hosting platform.

## Deploy on Vercel

This project includes `vercel.json`, which serves `prototype.html` at the root URL and routes all `/api/*` requests through the Python function in `api/index.py`.

In the Vercel project settings, add these environment variables before deploying:

```text
GOOGLE_DATA_API_KEY=...
GOOGLE_MAPS_BROWSER_KEY=...
X_BEARER_TOKEN=...
```

Keep all keys out of `vercel.json` and browser source. `GOOGLE_MAPS_BROWSER_KEY` is sent to the browser only through `/api/config` so that it never lives in the repository; restrict it in Google Cloud to your approved domains. The data and X keys stay server-only.

## Deploy with Docker

Build and run the production container:

```bash
docker build -t nammasutha .
docker run --rm -p 8000:8000 \
  -e GOOGLE_DATA_API_KEY \
  -e GOOGLE_MAPS_BROWSER_KEY \
  -e X_BEARER_TOKEN \
  nammasutha
```

For a hosted environment, set `GOOGLE_DATA_API_KEY`, `GOOGLE_MAPS_BROWSER_KEY`, and `X_BEARER_TOKEN` as environment variables in the host’s dashboard. The service automatically uses the host-provided `PORT` value.

Do not put private keys in `prototype.html` or commit `.env`.
