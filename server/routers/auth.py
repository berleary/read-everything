import html

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from server.fetchers import gmail, youtube
from server import ui


router = APIRouter(prefix="/auth")


def _error_page(title, message, status_code=400):
    safe_title = html.escape(title)
    safe_message = html.escape(message)
    return HTMLResponse(
        f"""<!DOCTYPE html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{safe_title}</title>
  </head>
  <body>
    <main style="max-width: 42rem; margin: 3rem auto; font-family: sans-serif; line-height: 1.5;">
      <h1>{safe_title}</h1>
      <p>{safe_message}</p>
    </main>
  </body>
</html>""",
        status_code=status_code,
    )


@router.get("/gmail")
async def gmail_auth_start(request: Request):
    if not gmail.client_secret_path().exists():
        return _error_page(
            "Gmail client secret missing",
            "Place gmail-client-secret.json at /config/gmail-client-secret.json and then try Connect Gmail again.",
        )
    return RedirectResponse(url=gmail.build_authorization_url(request), status_code=303)


@router.get("/gmail/callback")
async def gmail_auth_callback(request: Request, code: str | None = None):
    if not code:
        return _error_page("Missing Gmail code", "Google did not return an authorization code.", status_code=400)

    try:
        gmail.exchange_code_for_token(code, request)
    except Exception as exc:
        return _error_page("Gmail connection failed", f"Could not finish Gmail authorisation: {exc}", status_code=400)

    return RedirectResponse(url="/feed", status_code=303)


@router.get("/gmail/status", response_class=HTMLResponse)
async def gmail_auth_status(request: Request):
    return ui.templates.TemplateResponse(
        "partials/gmail_auth_status.html",
        {"request": request, "state": gmail.get_auth_state()},
    )


@router.get("/youtube/status", response_class=HTMLResponse)
async def youtube_auth_status(request: Request):
    return ui.templates.TemplateResponse(
        "partials/youtube_auth_status.html",
        {"request": request, "state": youtube.get_auth_state()},
    )
