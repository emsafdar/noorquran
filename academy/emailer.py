"""Outbound email over Brevo's HTTPS API.

Why Brevo: the free plan supports single-sender verification (a normal Gmail
address works) and sends over port 443, which is allowed on Vercel functions.
No SMTP port and no new Python dependency are required.

Configuration (Vercel env vars, never committed):
  BREVO_API_KEY       Brevo API key with sending permission
  BREVO_SENDER_EMAIL  verified sender address in Brevo
  BREVO_SENDER_NAME   optional display name (default: Noor-E-Quran)
"""
import html
import json
import urllib.error
import urllib.request

from django.conf import settings


class EmailDeliveryError(Exception):
    """Raised when the provider cannot accept the message."""


def send_password_reset_email(to_email, code, name=""):
    api_key = (settings.BREVO_API_KEY or "").strip()
    sender_email = (settings.BREVO_SENDER_EMAIL or "").strip()
    if not api_key or not sender_email:
        raise EmailDeliveryError("email_not_configured")

    safe_name = html.escape((name or "there")[:80])
    safe_code = html.escape(str(code))
    minutes = int(getattr(settings, "RESET_CODE_MINUTES", 15))
    payload = {
        "sender": {
            "name": (settings.BREVO_SENDER_NAME or "Noor-E-Quran")[:80],
            "email": sender_email,
        },
        "to": [{"email": to_email, "name": (name or "")[:80]}],
        "subject": "Your Noor-E-Quran password reset code",
        "textContent": (
            "Assalam o Alaikum %s,\n\n"
            "Your password reset code is: %s\n"
            "It expires in %d minutes. If you did not request this, ignore this email.\n"
            % (name or "there", code, minutes)
        ),
        "htmlContent": (
            "<div style='font-family:Arial,sans-serif;line-height:1.6'>"
            "<p>Assalam o Alaikum %s,</p>"
            "<p>Your password reset code is:</p>"
            "<p style='font-size:28px;font-weight:bold;letter-spacing:6px'>%s</p>"
            "<p>This code expires in %d minutes. If you did not request a reset, "
            "you can ignore this email.</p>"
            "</div>" % (safe_name, safe_code, minutes)
        ),
    }
    request = urllib.request.Request(
        settings.BREVO_API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "api-key": api_key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            # urlopen raises for 4xx/5xx; keep this as a defensive check only.
            if response.status >= 300:
                raise EmailDeliveryError("provider_http_%d" % response.status)
    except urllib.error.HTTPError as exc:
        # Never log the body (it echoes the recipient) or the API key.
        raise EmailDeliveryError("provider_http_%d" % exc.code) from None
    except Exception:
        raise EmailDeliveryError("provider_unavailable") from None
    return True
