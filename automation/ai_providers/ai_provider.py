import logging
from typing import Optional

logger = logging.getLogger(__name__)

try:
    from google import genai as google_genai  # type: ignore
except Exception:
    google_genai = None

google_generativeai = None


def generate_text(prompt: str, api_key: str, model_name: str) -> str:
    """
    Generate text using Google GenAI if available, otherwise fall back to google.generativeai.
    """
    if google_genai is not None:
        try:
            client = google_genai.Client(api_key=api_key)
            response = client.models.generate_content(model=model_name, contents=prompt)
            return (getattr(response, "text", None) or "").strip()
        except Exception as exc:
            logger.warning("google.genai failed, falling back to google.generativeai: %s", exc)

    global google_generativeai
    if google_generativeai is None:
        try:
            import google.generativeai as google_generativeai  # type: ignore
        except Exception as exc:
            raise RuntimeError("No Google GenAI client available") from exc

    google_generativeai.configure(api_key=api_key)
    model = google_generativeai.GenerativeModel(model_name)
    response = model.generate_content(prompt)
    return (getattr(response, "text", None) or "").strip()
