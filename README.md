# Resume Analyzer

A focused resume-to-job-description analysis app with a browser-configured Atenxion connection, SQLite persistence, PDF/DOCX uploads, callback handling, and result polling.

## Run locally

```powershell
python backend.py
```

Open <http://localhost:8000>. The app uses only Python's standard library. Set `PUBLIC_FILE_BASE` when Atenxion needs an externally reachable file origin, for example `https://your-public-host.example`.

## Deploy to Render

This repository includes `Dockerfile` and `render.yaml` for a Render web service. In Render, create a Blueprint from this repository and deploy the `resume-analyzer` service. The Blueprint provisions a persistent disk for SQLite and uploaded resumes.

After Render assigns the service URL, set `PUBLIC_FILE_BASE` to that URL in the service environment variables, for example `https://resume-analyzer.onrender.com`, then redeploy. Atenxion will use the resulting `/files/<filename>` URLs to retrieve uploaded resumes.

## Callback

The public callback is `POST /api/analysis/result`. The complete OpenAPI 3.0.3 definition is available at `GET /api/openapi.json`.
